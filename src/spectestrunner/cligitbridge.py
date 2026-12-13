# SPDX-License-Identifier: BSD-2-Clause
""" Bridge a Git repository to a test server. """

# Copyright (C) 2026 embedded brains GmbH & Co. KG
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
# 1. Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import argparse
import dataclasses
import logging
import os
import queue
import signal
import sys
import threading
import time
from typing import Any, Callable, Optional

import grpc
from specitems import get_arguments

from spectestrunner import gitproto, gitwire, image, logring, steps
from spectestrunner.exitcodes import EXIT_INTERRUPTED, EXIT_OK, EXIT_TRANSPORT

# pylint: disable=no-name-in-module
from spectestrunner import (GRPCDescribeTargetRequest, GRPCLogRequest,
                            GRPCServiceStub)  # type: ignore

#: The source name of the log records of the bridge.
LOG_SOURCE_BRIDGE = "spectestgitbridge"

#: The source name of the log records of the test server.
LOG_SOURCE_SERVER = "spectestserver"

#: The request kinds which run no step and which the bridge answers first.
_SHORT_KINDS = (gitproto.KIND_DESCRIBE_TARGET, gitproto.KIND_READ_LOG)

#: The reason of the response of a discarded request.
_DISCARD_REASON = "the operator discarded all queued requests"


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"'{value}' is not positive")
    return number


def _get_arguments(argv: list[str]) -> argparse.Namespace:

    def _add_arguments(parser):
        parser.add_argument("--remote",
                            help="the Git remote used as transport",
                            required=True)
        parser.add_argument("--work-dir",
                            help="the local Git repository of the bridge",
                            required=True)
        parser.add_argument("--server-address",
                            help="the server address",
                            default="localhost:50051")
        parser.add_argument("--poll-interval",
                            help="the remote polling interval",
                            type=float,
                            default=15.0)
        parser.add_argument("--response-retention",
                            help="the retention of responses in seconds",
                            type=float,
                            default=86400.0)
        parser.add_argument("--max-attempts",
                            help="the attempts per request before rejection",
                            type=int,
                            default=3)
        parser.add_argument("--max-parallel",
                            help="the run steps requests which run at once",
                            type=_positive_int,
                            default=4)
        parser.add_argument("--once",
                            help="process the pending requests and exit",
                            action="store_true")
        parser.add_argument("--discard",
                            help="discard the queued requests and exit",
                            action="store_true")

    return get_arguments(argv,
                         description=cligitbridge.__doc__,
                         add_arguments=(_add_arguments, ))


def _classify(
        refs: dict[str, str]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """ Return the request references and responses of the reference map. """
    requests: dict[str, list[str]] = {}
    responses: dict[str, str] = {}
    for ref, commit in refs.items():
        if ref.startswith(gitproto.REQUESTS_PREFIX + "/"):
            try:
                _, request_id = gitproto.split_request_ref(ref)
            except gitproto.ProtocolError as err:
                logging.warning("ignoring %s: %s", ref, err)
                continue
            if request_id != commit:
                logging.warning(
                    "ignoring %s: it does not name its own "
                    "commit %s", ref, commit)
                continue
            requests.setdefault(request_id, []).append(ref)
        elif ref.startswith(gitproto.RESPONSES_PREFIX + "/"):
            try:
                responses[gitproto.split_response_ref(ref)] = commit
            except gitproto.ProtocolError as err:
                logging.warning("ignoring %s: %s", ref, err)
    return requests, responses


def _pending(requests: dict[str, list[str]],
             responses: dict[str, str]) -> list[str]:
    """ Return the identifiers of the requests which have no response. """
    return [
        request_id for request_id in requests if request_id not in responses
    ]


def _is_exclusive(payload: dict[str, Any]) -> bool:
    """
    Return whether the run steps request has to run alone.

    An action or a wait step leaves state behind which a later step of the
    same sequence depends on.  A request for another target of the same image
    runner could change that state between the two steps.
    """
    return any(step["kind"] != steps.STEP_IMAGE for step in payload["steps"])


@dataclasses.dataclass
class _Job:  # pylint: disable=too-many-instance-attributes
    """ Holds a run steps request which a worker thread runs. """
    request_id: str
    target: str
    exclusive: bool
    request_steps: list[dict[str, Any]]
    context: steps.Context

    #: The results of the steps which finished so far.
    results: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    #: The reason of the discard, if a discard request stops the job.
    reason: Optional[str] = None

    #: This event tells the worker to stop at the next step boundary.
    discarded: threading.Event = dataclasses.field(
        default_factory=threading.Event)


class Bridge:  # pylint: disable=too-many-instance-attributes
    """
    Polls a Git remote for requests and answers them through gRPC.

    The main thread runs every Git command and answers the discard, describe
    target and malformed requests itself.  A worker thread runs each run steps
    request.  The requests of one target run in the order of their age.  A
    request which has to run alone waits until every other run finished, and
    no younger run starts before it.
    """

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.repo = gitwire.Repository(args.work_dir)
        self.repo.init()
        self.attempts: dict[str, int] = {}
        self.stop = False
        self.queue: list[str] = []
        self.running: dict[str, _Job] = {}
        self.done: queue.Queue[tuple[_Job,
                                     Optional[Exception]]] = queue.Queue()
        self.answered = False
        self.discards: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        self.discard_counts: dict[str, int] = {}
        self.payloads: dict[str, dict[str, Any]] = {}
        self.times: dict[str, int] = {}
        self.ring = logring.LogRing()
        logging.getLogger().addHandler(self.ring)

    def _refs(self) -> tuple[dict[str, list[str]], dict[str, str]]:
        """ Return the request references and responses by identifier. """
        remote = self.repo.remote_refs(self.args.remote, gitproto.REF_PATTERN)
        local = self.repo.local_refs(gitproto.REF_PREFIX)
        if remote != local:
            logging.debug("remote references changed, fetching")
            self.repo.fetch(self.args.remote,
                            f"+{gitproto.REF_PATTERN}:{gitproto.REF_PATTERN}",
                            prune=True)
            local = self.repo.local_refs(gitproto.REF_PREFIX)
        return _classify(local)

    def _describe_target(self, request_id: str, payload: dict[str,
                                                              Any]) -> str:
        """ Return the description of the target of the request. """
        gitproto.check_describe_target_request(payload)
        with grpc.insecure_channel(self.args.server_address) as channel:
            try:
                response = GRPCServiceStub(channel).request_describe_target(
                    GRPCDescribeTargetRequest(target_id=payload["target"]),
                    timeout=steps.CALL_TIMEOUT_MARGIN,
                    metadata=logring.request_id_metadata(request_id))
            except grpc.RpcError as err:
                raise steps.classify(err) from err
        return response.description

    def _server_log(self, payload: dict[str, Any]) -> logring.Selection:
        """ Return the stored log records of the test server. """
        lines = []
        omitted = 0
        with grpc.insecure_channel(self.args.server_address) as channel:
            for response in GRPCServiceStub(channel).request_log(
                    GRPCLogRequest(stored=True,
                                   begin_time=payload["begin_time"],
                                   end_time=payload["end_time"],
                                   request_id=payload["request_id"],
                                   max_records=payload["max_records"]),
                    timeout=steps.CALL_TIMEOUT_MARGIN):
                if response.omitted:
                    omitted = response.omitted
                else:
                    lines.append(response.data)
        return logring.Selection(lines, omitted)

    def _read_log(
        self,
        payload: dict[str,
                      Any]) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
        """
        Return the log entries of the response and the files which hold the
        records.

        A test server which does not answer leaves an entry with an error,
        since the records of the bridge may tell why.
        """
        gitproto.check_read_log_request(payload)
        logs: list[dict[str, Any]] = []
        files: dict[str, bytes] = {}

        def _add(source: str, selection: logring.Selection) -> None:
            file = gitproto.log_file(source)
            files[file] = "".join(f"{line}\n"
                                  for line in selection.lines).encode("utf-8")
            logs.append({
                "source": source,
                "file": file,
                "records": len(selection.lines),
                "omitted": selection.omitted,
            })

        _add(
            LOG_SOURCE_BRIDGE,
            self.ring.select(begin=payload["begin_time"],
                             end=payload["end_time"],
                             request_id=payload["request_id"],
                             max_records=payload["max_records"]))
        try:
            selection = self._server_log(payload)
        except grpc.RpcError as err:
            logging.error("could not read the log of the test server: %s", err)
            logs.append({
                "source": LOG_SOURCE_SERVER,
                "error": str(steps.classify(err)),
            })
        else:
            _add(LOG_SOURCE_SERVER, selection)
        return logs, files

    def _load_images(self, commit: str,
                     request_steps: list[dict[str, Any]]) -> dict[int, bytes]:
        """
        Return the image data of the request by step index.

        Every image is fetched and checked before the first step runs.  A
        request which is rejected half way through has already activated
        resources which its response cannot mention.
        """
        blobs = self.repo.tree_entries(commit)
        data = {}
        for index, step in enumerate(request_steps):
            if step["kind"] != steps.STEP_IMAGE:
                continue
            object_id = blobs.get(step["file"])
            if object_id is None:
                raise gitproto.ProtocolError(
                    f"the commit has no '{step['file']}' file")
            content = self.repo.blob(object_id)
            digest = image.get_digest(content)
            logging.debug("step %d: '%s' has %d bytes and digest %s", index,
                          step["file"], len(content), digest)
            if digest != step["digest"]:
                raise gitproto.ProtocolError(
                    f"'{step['file']}' has digest {digest} instead of "
                    f"{step['digest']}")
            data[index] = content
        return data

    def _make_tree(self, files: dict[str, bytes]) -> str:
        """ Return the tree of the files, each one level below the root. """
        entries: dict[str, Any] = {}
        for file, content in files.items():
            directory, name = file.split("/")
            entries.setdefault(directory,
                               {})[name] = (gitwire.MODE_FILE,
                                            self.repo.hash_object(content))
        return self.repo.make_tree(entries)

    def _push_response(self, request_id: str, status: str,
                       results: list[dict[str, Any]], details: dict[str, Any],
                       files: dict[str, bytes]) -> None:
        """
        Build and push the response commit of the request.

        The output of a run goes into a blob of the commit, so the result
        gains the name of that file here.  A step result on its own carries
        the bytes and knows nothing about a commit.  The files go into the
        commit as they are.
        """
        files = dict(files)
        payload = []
        for index, result in enumerate(results):
            record = dict(result)
            output = record.pop("output", None)
            if output is not None:
                record["file"] = gitproto.output_file(
                    index, os.path.basename(record["path"]))
                files[record["file"]] = output
            payload.append(record)
        message = gitproto.encode_response(request_id,
                                           status,
                                           payload,
                                           details=details)
        logging.debug("response message:\n%s", message)
        commit = self.repo.commit_tree(self._make_tree(files), message)
        self.repo.create_remote_ref(self.args.remote,
                                    gitproto.response_ref(request_id), commit)
        logging.info("responded to %s with '%s'", request_id, status)

    def _is_answered(self, request_id: str) -> bool:
        """ Return whether the remote already has a response. """
        ref = gitproto.response_ref(request_id)
        try:
            return ref in self.repo.remote_refs(self.args.remote, ref)
        except gitwire.GitError:
            return False

    def _publish(self,
                 request_id: str,
                 status: str,
                 results: list[dict[str, Any]],
                 reason: Optional[str],
                 files: Optional[dict[str, bytes]] = None,
                 **details: Any) -> bool:
        """
        Push the response and return whether the request is answered.  The
        files go into the commit.  The details are additional keys of the
        response payload.
        """
        if reason is not None:
            details["reason"] = reason
        try:
            self._push_response(request_id, status, results, details, files
                                or {})
        except gitwire.GitError as err:
            if not self._is_answered(request_id):
                logging.error("could not answer %s: %s", request_id, err)
                return False
            logging.warning("%s is already answered by another bridge",
                            request_id)
        self.attempts.pop(request_id, None)
        self.answered = True
        return True

    def _reject(self,
                request_id: str,
                reason: str,
                results: Optional[list[dict[str, Any]]] = None) -> bool:
        """ Push a rejected response and return whether it is answered. """
        logging.error("reject %s: %s", request_id, reason)
        return self._publish(request_id, gitproto.STATUS_REJECTED, results
                             or [], reason)

    def _reject_discarded(self, request_id: str, reason: str,
                          results: list[dict[str, Any]]) -> None:
        """
        Reject the discarded request.  If the response cannot be pushed, keep
        the reason and the results, so that a later poll pushes the response
        and the request never runs again.
        """
        if not self._reject(request_id, reason, results):
            self.discards[request_id] = (reason, results)

    def _push_discards(self, pending: list[str]) -> list[str]:
        """
        Push the rejected responses of the discarded requests which are
        still pending and return the pending requests which may run.  Forget
        a discarded request which is no longer pending, since another bridge
        answered it or the submitter withdrew it.
        """
        discarded = set(self.discards)
        for request_id, (reason, results) in list(self.discards.items()):
            if request_id not in pending or self._reject(
                    request_id, reason, results):
                del self.discards[request_id]
        return [
            request_id for request_id in pending if request_id not in discarded
        ]

    def _complete(self,
                  request_id: str,
                  results: list[dict[str, Any]],
                  files: Optional[dict[str, bytes]] = None,
                  **details: Any) -> None:
        """ Push a completed response or count a failed attempt. """
        if not self._publish(request_id, gitproto.STATUS_COMPLETED, results,
                             None, files, **details):
            self._count_attempt(request_id, "the response was not pushed")

    def _count_attempt(self, request_id: str, reason: object) -> None:
        """ Record a failed attempt and reject the request past the limit. """
        attempt = self.attempts.get(request_id, 0) + 1
        self.attempts[request_id] = attempt
        if attempt < self.args.max_attempts:
            logging.warning("attempt %d for %s failed: %s", attempt,
                            request_id, reason)
            return
        self._reject(request_id, f"{attempt} attempts failed, last: {reason}")

    def _read(self, request_id: str) -> Optional[dict[str, Any]]:
        """
        Return the payload of a well formed request.

        A malformed request is rejected and an unreadable one counts a failed
        attempt.  Both yield None.
        """
        try:
            payload = self._decode(request_id)
            kind = payload["kind"]
            if kind == gitproto.KIND_RUN_STEPS:
                gitproto.check_run_steps_request(payload)
            elif kind == gitproto.KIND_DESCRIBE_TARGET:
                gitproto.check_describe_target_request(payload)
            elif kind == gitproto.KIND_READ_LOG:
                gitproto.check_read_log_request(payload)
            elif kind == gitproto.KIND_DISCARD:
                gitproto.check_discard_request(payload)
            else:
                raise gitproto.ProtocolError(f"unsupported kind '{kind}'")
        except gitproto.ProtocolError as err:
            self._reject(request_id, str(err))
            return None
        except gitwire.GitError as err:
            self._count_attempt(request_id, err)
            return None
        return payload

    def _decode(self, request_id: str) -> dict[str, Any]:
        """
        Return the decoded payload of the request.  A commit never changes,
        so the payload stays valid as long as the request is pending.
        """
        payload = self.payloads.get(request_id)
        if payload is None:
            message = self.repo.commit_message(request_id)
            logging.debug("request %s message:\n%s", request_id, message)
            payload = gitproto.decode_request(message)
            logging.debug("request %s is '%s' from '%s' for target '%s'",
                          request_id, payload["kind"],
                          payload.get("submitter"), payload.get("target"))
            self.payloads[request_id] = payload
        return payload

    def _rank(self, request_id: str) -> int:
        """
        Return the rank of the request in the queue.  A discard request goes
        first and a request which runs no step second.  A request which cannot
        be read counts as a run, so that its processing rejects it in the
        order of its age.
        """
        try:
            payload = self._decode(request_id)
        except (gitproto.ProtocolError, gitwire.GitError):
            return 2
        kind = payload["kind"]
        if kind == gitproto.KIND_DISCARD:
            return 0
        return 1 if kind in _SHORT_KINDS else 2

    def _time(self, commit: str) -> Optional[int]:
        """ Return the time of the commit, or None if it is unreadable. """
        when = self.times.get(commit)
        if when is None:
            try:
                when = self.repo.commit_time(commit)
            except gitwire.GitError as err:
                logging.warning("could not read the time of %s: %s", commit,
                                err)
                return None
            self.times[commit] = when
        return when

    def _age(self, commit: str) -> float:
        """ Return the age of the commit in seconds, or zero if unreadable. """
        when = self._time(commit)
        return 0.0 if when is None else time.time() - when

    def _discard_older(self, request_id: str, payload: dict[str, Any]) -> int:
        """
        Discard the requests which are not younger than the discard request
        and return their number.  Another discard request is not discarded.

        A queued request gets a rejected response at once.  A running request
        stops at the next step boundary and its worker answers it.  A running
        image step runs to its end, since the server finishes it anyway.
        """
        limit = self._time(request_id)
        if limit is None:
            limit = sys.maxsize
        reason = (f"the discard request {request_id} of "
                  f"'{payload.get('submitter')}' discarded it")

        def _is_older(other: str) -> bool:
            when = self._time(other)
            return when is not None and when <= limit

        count = 0
        for other in list(self.queue):
            if self._rank(other) != 0 and _is_older(other):
                self.queue.remove(other)
                self._reject_discarded(other, reason, [])
                count += 1
        if payload.get("running", False):
            for job in self.running.values():
                if job.reason is None and _is_older(job.request_id):
                    logging.info("stop %s at the next step boundary",
                                 job.request_id)
                    job.reason = reason
                    job.discarded.set()
                    count += 1
        logging.info("discarded %d requests for %s", count, request_id)
        return count

    def _serve(self, request_id: str, payload: dict[str, Any]) -> None:
        """ Answer a request which runs no step in this thread. """
        kind = payload["kind"]
        details: dict[str, Any] = {"kind": kind}
        files: dict[str, bytes] = {}
        try:
            if kind == gitproto.KIND_DISCARD:
                count = self.discard_counts.get(
                    request_id, 0) + self._discard_older(request_id, payload)
                self.discard_counts[request_id] = count
                details["discarded"] = count
            elif kind == gitproto.KIND_READ_LOG:
                details["logs"], files = self._read_log(payload)
            else:
                details["description"] = self._describe_target(
                    request_id, payload)
        except steps.StepError as err:
            self._reject(request_id, str(err))
            return
        except steps.TransientError as err:
            self._count_attempt(request_id, err)
            return
        self._complete(request_id, [], files, **details)

    def _work(self, job: _Job) -> None:
        """ Run the steps of the job in a worker thread. """

        def _is_stopped() -> bool:
            return self.stop or job.discarded.is_set()

        error: Optional[Exception] = None
        with self.ring.track(job.request_id):
            try:
                # The channel belongs to the worker, since a sequence which is
                # not run to its end would otherwise leave it to the garbage
                # collector.
                with grpc.insecure_channel(
                        self.args.server_address) as channel:
                    sequence = steps.run_steps(GRPCServiceStub(channel),
                                               job.context, job.request_steps,
                                               _is_stopped)

                    # A discard may arrive before any step starts.  The
                    # sequence checks a stop only in a wait.
                    while not job.discarded.is_set():
                        result = next(sequence, None)
                        if result is None:
                            break
                        job.results.append(result)
            except Exception as err:  # pylint: disable=broad-exception-caught
                error = err
        self.done.put((job, error))

    def _start(self, request_id: str, payload: dict[str, Any],
               exclusive: bool) -> Optional[_Job]:
        """ Start a worker for the run steps request and return its job. """
        try:
            data = self._load_images(request_id, payload["steps"])
        except gitproto.ProtocolError as err:
            self._reject(request_id, str(err))
            return None
        except gitwire.GitError as err:
            self._count_attempt(request_id, err)
            return None
        job = _Job(request_id=request_id,
                   target=payload["target"],
                   exclusive=exclusive,
                   request_steps=payload["steps"],
                   context=steps.Context(target=payload["target"],
                                         timeout=float(payload["timeout"]),
                                         data=data,
                                         request_id=request_id))
        logging.info("start %s on %s%s", request_id, job.target,
                     " alone" if exclusive else "")
        self.running[request_id] = job
        threading.Thread(target=self._work,
                         args=(job, ),
                         name=f"bridge-{request_id[:12]}",
                         daemon=True).start()
        return job

    def _finish(self, job: _Job, error: Optional[Exception]) -> None:
        """ Answer the request of a job which its worker ended. """
        if error is not None and not isinstance(
                error, (steps.Stopped, steps.TransientError)):
            raise error
        request_id = job.request_id
        count = len(job.request_steps)
        if job.reason is not None:
            results = list(job.results)
            if len(results) < count:
                results.append(
                    steps.bare_result(job.request_steps[len(results)],
                                      f"{steps.STATUS_UNREACHED}discarded"))
                results.extend(
                    steps.bare_result(step, steps.STATUS_SKIPPED)
                    for step in job.request_steps[len(results):])
            self._reject_discarded(request_id, job.reason, results)
        elif error is None:
            self._complete(request_id,
                           job.results,
                           kind=gitproto.KIND_RUN_STEPS)
        elif isinstance(error, steps.Stopped):
            logging.info("%s, so %s stays pending", error, request_id)
        else:
            self._count_attempt(request_id, error)

    def _take(self, request_id: str) -> bool:
        """
        Return whether the request is still submitted and remove it from the
        queue.  A submitter withdraws a request while it waits.  A Git error
        leaves the request at its place in the queue.
        """
        submitted = self.repo.remote_refs(
            self.args.remote, gitproto.request_ref_pattern(request_id))
        self.queue.remove(request_id)
        if submitted:
            return True
        logging.info("skip withdrawn %s", request_id)
        return False

    def _dispatch(self) -> None:
        """ Start every queued request which may start now. """
        runs = list(self.running.values())
        busy = {job.target for job in runs}
        barrier = any(job.exclusive for job in runs)
        for request_id in list(self.queue):
            if self.stop:
                logging.debug("stop before %s", request_id)
                return
            if request_id not in self.queue:
                continue
            with self.ring.track(request_id):
                payload = self._read(request_id)
                if payload is None:
                    self.queue.remove(request_id)
                    continue
                if payload["kind"] != gitproto.KIND_RUN_STEPS:
                    if self._take(request_id):
                        self._serve(request_id, payload)
                    continue
                if barrier:
                    continue
                exclusive = _is_exclusive(payload)
                if exclusive and runs:
                    barrier = True
                    continue
                if not exclusive and (payload["target"] in busy
                                      or len(runs) >= self.args.max_parallel):
                    continue
                if not self._take(request_id):
                    continue
                job = self._start(request_id, payload, exclusive)
            if job is not None:
                runs.append(job)
                busy.add(job.target)
                barrier = exclusive

    def _guard(self, action: Callable[[], Any]) -> None:
        """ Run the action and log a Git error instead of raising it. """
        try:
            action()
        except gitwire.GitError as err:
            logging.error("%s", err)

    def _collect(self, timeout: Optional[float]) -> bool:
        """
        Wait up to the timeout for a worker to end, answer its request and
        start what may start afterwards.  Return whether a worker ended.
        """
        try:
            job, error = self.done.get(timeout=timeout)
        except queue.Empty:
            return False
        del self.running[job.request_id]
        with self.ring.track(job.request_id):
            self._finish(job, error)
        self._guard(self._dispatch)
        return True

    def _fetch(self) -> tuple[dict[str, list[str]], dict[str, str]]:
        """ Rebuild the queue from the remote and return its references. """
        requests, responses = self._refs()
        live = set(requests) | set(responses.values())
        self.payloads = {
            commit: payload
            for commit, payload in self.payloads.items() if commit in live
        }
        self.times = {
            commit: when
            for commit, when in self.times.items() if commit in live
        }
        self.discard_counts = {
            request_id: count
            for request_id, count in self.discard_counts.items()
            if request_id in requests and request_id not in responses
        }
        pending = [
            request_id for request_id in self._push_discards(
                _pending(requests, responses))
            if request_id not in self.running
        ]
        pending.sort(key=lambda request_id: (self._rank(request_id), -self.
                                             _age(request_id), request_id))
        logging.debug("fetch: %d requests, %d answered, %d running, queue %s",
                      len(requests), len(responses), len(self.running),
                      pending)
        self.queue = pending
        return requests, responses

    def _reap(self, requests: dict[str, list[str]],
              responses: dict[str, str]) -> None:
        """ Delete the references of requests past the retention. """
        for request_id, commit in responses.items():
            if self._age(commit) < self.args.response_retention:
                continue
            logging.info("reap answered %s", request_id)
            self._delete(gitproto.response_ref(request_id))
            for ref in requests.get(request_id, []):
                self._delete(ref)
        for request_id, refs in requests.items():
            if request_id in responses or request_id in self.running:
                continue
            if self._age(request_id) < self.args.response_retention:
                continue
            logging.warning("reap abandoned %s", request_id)
            for ref in refs:
                self._delete(ref)

    def _delete(self, ref: str) -> None:
        try:
            self.repo.delete_remote_ref(self.args.remote, ref)
        except gitwire.GitError as err:
            logging.warning("could not delete %s: %s", ref, err)

    def _poll(self) -> None:
        """ Poll the remote once and start what may start. """
        requests, responses = self._fetch()
        self._dispatch()
        self._reap(requests, responses)

    def tick(self) -> bool:
        """
        Poll the remote once and process everything which is pending.  The
        call returns when every request which it started ended.  Return
        whether a request is answered.

        A submitter may push its next request while the bridge runs the
        previous one.  The pending requests are read once at the start, so
        such a request waits for the next tick.
        """
        self.answered = False
        requests, responses = self._fetch()
        self._guard(self._dispatch)
        while self.running:
            self._collect(None)
        self._reap(requests, responses)
        return self.answered

    def discard(self) -> int:
        """
        Reject every queued request and return the number which survive.

        The response commit needs no object of the request, so the remote
        references are enough and the queue is never fetched.
        """
        requests, responses = _classify(
            self.repo.remote_refs(self.args.remote, gitproto.REF_PATTERN))
        pending = sorted(_pending(requests, responses))
        discarded = 0
        for request_id in pending:
            if self.stop:
                logging.debug("stop before %s", request_id)
                break
            if self._publish(request_id, gitproto.STATUS_REJECTED, [],
                             _DISCARD_REASON):
                discarded += 1
        logging.info("discarded %d of %d queued requests", discarded,
                     len(pending))
        return len(pending) - discarded

    def run(self) -> None:
        """
        Poll the remote until the process is asked to stop.  After the stop,
        wait for the running requests.

        An answer is followed by the next poll at once, since its submitter
        may wait with the next request.  A transient failure answers nothing,
        so its retries keep the poll interval.
        """
        if self.args.once:
            self._guard(self.tick)
            return
        while not self.stop:
            self.answered = False

            # The wait below is skipped after an answer and for a poll
            # interval of zero, so collect the ended workers here as well.
            while self._collect(0.0):
                pass
            self._guard(self._poll)
            deadline = time.monotonic() + self.args.poll_interval
            while (not self.stop and not self.answered
                   and time.monotonic() < deadline):
                self._collect(min(1.0, deadline - time.monotonic()))
        while self.running:
            self._collect(None)


def _discard(bridge: Bridge) -> int:
    """ Discard the queue and return the exit code of the command. """
    try:
        survivors = bridge.discard()
    except gitwire.GitError as err:
        logging.error("%s", err)
        return EXIT_TRANSPORT
    if not survivors:
        return EXIT_OK
    if bridge.stop:
        return EXIT_INTERRUPTED
    return EXIT_TRANSPORT


def cligitbridge(argv: list[str] = sys.argv) -> int:
    """ Bridge a Git repository to a test server. """
    args = _get_arguments(argv[1:])
    bridge = Bridge(args)

    def _stop(_signum, _frame):
        logging.info("stop requested, finishing the running requests")
        bridge.stop = True

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, _stop)
    if args.discard:
        return _discard(bridge)
    bridge.run()
    return EXIT_OK
