# SPDX-License-Identifier: BSD-2-Clause
""" Test the Git mediated test server protocol. """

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
import logging
import os
import signal
import stat
import subprocess
import threading
import time

import grpc
import pytest

from spectestrunner import (cligitbridge, cligitlog, cligitrun, gitclient,
                            gitproto, gitwire, image, logring, steps)
from spectestrunner.exitcodes import (EXIT_INTERRUPTED, EXIT_MISSING, EXIT_OK,
                                      EXIT_REJECTED, EXIT_TIMEOUT,
                                      EXIT_TRANSPORT)

# pylint: disable=no-name-in-module
from spectestrunner import GRPCLogResponse

_NM = """#!/bin/sh
echo "0000000000001000 T bsp_reset"
echo "0000000000002000 T main"
"""

_STRIP = """#!/bin/sh
# usage: strip -g -o OUTPUT INPUT
cp "$4" "$3"
"""


def _write_tool(path, text):
    with open(path, "w", encoding="utf-8") as out:
        out.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


class _Response:  # pylint: disable=too-few-public-methods
    """ Mimics a GRPCRunImageResponse. """

    def __init__(self, path, output, status):
        self.target_id = "aarch64/zynqmp_apu"
        self.path = path
        self.digest = "digest"
        self.output = output
        self.status = status
        self.load_duration_in_seconds = 1.5
        self.execution_duration_in_seconds = 2.5


class _Description:  # pylint: disable=too-few-public-methods
    """ Mimics a GRPCDescribeTargetResponse. """

    def __init__(self, description):
        self.description = description


class _Channel:  # pylint: disable=too-few-public-methods

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _RpcError(grpc.RpcError):

    def __init__(self, code):
        super().__init__()
        self._code = code

    def code(self):
        return self._code


class _ActionResponse:  # pylint: disable=too-few-public-methods
    """ Mimics a GRPCActionResponse. """

    def __init__(self, request, status):
        self.uid = request.uid
        self.action = request.action
        self.status = status


class _Stub:
    """ Answers run image and action requests with canned responses. """

    #: The error raised instead of answering, if any.
    error = None

    #: The requests received so far.
    requests = []

    #: The metadata of each request received so far.
    metadata = []

    #: The stored log lines of the server.
    log_lines = []

    #: The omitted count of the stored log of the server.
    log_omitted = 0

    #: The error raised by a log request only, if any.
    log_error = None

    #: The action status by action string, defaulting to success.
    action_status = {}

    #: The status reported for every image run.
    image_status = "success"

    #: The error raised by an image run only, if any.
    image_error = None

    def __init__(self, _channel):
        pass

    def request_run_image(self, request, timeout=None, metadata=()):
        # pylint: disable=unused-argument
        _Stub.requests.append(request)
        _Stub.metadata.append(metadata)
        if _Stub.error is not None:
            raise _Stub.error
        if _Stub.image_error is not None:
            raise _Stub.image_error
        return _Response(request.path, b"output of " + request.data,
                         _Stub.image_status)

    def request_describe_target(self, request, timeout=None, metadata=()):
        assert timeout is not None, "a description needs a deadline"
        _Stub.requests.append(request)
        _Stub.metadata.append(metadata)
        if _Stub.error is not None:
            raise _Stub.error
        return _Description(f"description of {request.target_id}")

    def request_log(self, request, timeout=None):
        assert timeout is not None, "a log request needs a deadline"
        assert request.stored, "the bridge reads the stored records"
        _Stub.requests.append(request)
        if _Stub.log_error is not None:
            raise _Stub.log_error
        for line in _Stub.log_lines:
            yield GRPCLogResponse(data=line)
        if _Stub.log_omitted:
            yield GRPCLogResponse(omitted=_Stub.log_omitted)

    def request_action(self, request, timeout=None, metadata=()):
        assert timeout is not None, "an action needs a deadline"
        _Stub.requests.append(request)
        _Stub.metadata.append(metadata)
        if _Stub.error is not None:
            raise _Stub.error
        return _ActionResponse(
            request,
            _Stub.action_status.get(request.action,
                                    f"success: done {request.action}"))


@pytest.fixture(name="bench")
def _bench(tmp_path, monkeypatch):
    """ Provide a remote repository, fake tools and a fake gRPC service. """
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--quiet",
                    str(remote)],
                   check=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    _Stub.error = None
    _Stub.requests = []
    _Stub.metadata = []
    _Stub.log_lines = []
    _Stub.log_omitted = 0
    _Stub.log_error = None
    _Stub.action_status = {}
    _Stub.image_status = "success"
    _Stub.image_error = None
    monkeypatch.setattr(cligitbridge, "GRPCServiceStub", _Stub)
    monkeypatch.setattr(cligitbridge.grpc, "insecure_channel",
                        lambda _address: _Channel())

    class _Bench:  # pylint: disable=too-few-public-methods
        """ Holds the paths of one test bench. """

        def __init__(self):
            self.remote = str(remote)
            self.tmp_path = tmp_path
            self.nm = _write_tool(str(tools / "nm"), _NM)
            self.strip = _write_tool(str(tools / "strip"), _STRIP)

        def image(self, name, content):
            """ Create a fake executable and return its path. """
            path = tmp_path / name
            path.write_bytes(content)
            return str(path)

        def submit(self, *extra, images=()):
            """ Run the submitter and return its exit status. """
            return cligitrun.cligitrun([
                "spectestgitrun", "--remote", self.remote, "--submitter",
                "tester", "--nm", self.nm, "--strip", self.strip, "--target",
                "aarch64/zynqmp_apu", "--poll-interval", "0.01",
                "--wait-timeout", "10", *extra
            ] + list(images))

        def bridge(self, *extra):
            """ Run one bridge tick. """
            return cligitbridge.cligitbridge([
                "spectestgitbridge", "--remote", self.remote, "--work-dir",
                str(tmp_path / "bridge.git"), "--once", *extra
            ])

        def discard(self, *extra):
            """ Run the bridge in the discard mode. """
            return cligitbridge.cligitbridge([
                "spectestgitbridge", "--remote", self.remote, "--work-dir",
                str(tmp_path / "bridge.git"), "--discard", *extra
            ])

        def refs(self):
            """ Return the protocol references of the remote. """
            repo = gitwire.Repository(str(remote))
            return repo.remote_refs(str(remote), gitproto.REF_PATTERN)

        def hand(self):
            """ Return a repository for hand crafted commits. """
            repo = gitwire.Repository(str(tmp_path / "hand.git"))
            repo.init()
            return repo

        def push(self, commit, ref):
            """ Push a commit to a reference of the remote. """
            self.hand().push(self.remote, f"{commit}:{ref}")

        def deny_responses(self):
            """ Make the remote refuse every response reference. """
            _write_tool(
                str(remote / "hooks" / "pre-receive"), "#!/bin/sh\n"
                "while read -r old new ref; do\n"
                '  case "$ref" in ' + gitproto.RESPONSES_PREFIX + '/*)\n'
                '    echo "responses are refused" >&2; exit 1;;\n'
                "  esac\n"
                "done\n"
                "exit 0\n")

        def deny_deletions(self):
            """ Make the remote refuse every reference deletion. """
            _write_tool(
                str(remote / "hooks" / "pre-receive"), "#!/bin/sh\n"
                "while read -r old new ref; do\n"
                '  case "$new" in ' + "0" * 40 + ')\n'
                '    echo "deletions are refused" >&2; exit 1;;\n'
                "  esac\n"
                "done\n"
                "exit 0\n")

    return _Bench()


def test_round_trip(bench, capsys):
    """ A submitted request is answered and both references are removed. """
    exe = bench.image("ticker.exe", b"\x7fELF-ticker")
    assert bench.submit("--no-wait", images=[exe]) == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()

    refs = bench.refs()
    assert gitproto.request_ref("tester", request_id) in refs
    assert gitproto.response_ref(request_id) not in refs

    assert bench.bridge() == 0
    assert gitproto.response_ref(request_id) in bench.refs()

    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK
    assert "output of \x7fELF-ticker" in capsys.readouterr().out
    assert not bench.refs()


def test_request_carries_breakpoints_and_digest(bench, capsys):
    """ The request reaches the server with breakpoints and a real digest. """
    exe = bench.image("ticker.exe", b"\x7fELF-ticker")
    bench.submit("--no-wait", images=[exe])
    capsys.readouterr()
    bench.bridge()
    assert len(_Stub.requests) == 1
    request = _Stub.requests[0]
    assert list(request.breakpoints) == [0x1000]
    assert request.digest == image.get_digest(b"\x7fELF-ticker")
    assert request.data == b"\x7fELF-ticker"


def test_multiple_images_in_one_commit(bench, capsys):
    """ One commit carries a batch and one response carries all results. """
    images = [
        bench.image("a.exe", b"aaa"),
        bench.image("b.exe", b"bbb"),
    ]
    bench.submit("--no-wait", images=images)
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK
    out = capsys.readouterr().out
    assert "output of aaa" in out
    assert "output of bbb" in out


def test_binary_output_is_byte_exact(bench, capsys):
    """ Output bytes survive the commit round trip unchanged. """
    exe = bench.image("t.exe", b"\x00\x01\x02\xff")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    commit = bench.refs()[gitproto.response_ref(request_id)]
    payload = gitproto.decode_response(repo.commit_message(commit))
    blobs = repo.tree_entries(commit)
    data = repo.blob(blobs[payload["results"][0]["file"]])
    assert data == b"output of \x00\x01\x02\xff"


def test_bridge_is_idempotent(bench, capsys):
    """ A second tick does not run an already answered request again. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    capsys.readouterr()
    bench.bridge()
    bench.bridge()
    assert len(_Stub.requests) == 1


def test_unsupported_kind_is_rejected(bench, capsys):
    """ An unknown request kind yields a rejected response. """
    repo = gitwire.Repository(str(bench.tmp_path / "hand.git"))
    repo.init()
    message = gitproto.encode_message("spectest: bogus",
                                      "--- spectest-request ---", {
                                          "version": gitproto.VERSION,
                                          "kind": "action",
                                      })
    commit = repo.commit_tree(repo.make_tree({}), message)
    repo.push(bench.remote,
              f"{commit}:{gitproto.request_ref('tester', commit)}")

    assert bench.bridge() == 0
    assert bench.submit("--collect", commit) == cligitrun.EXIT_REJECTED
    assert not _Stub.requests


def test_digest_mismatch_is_rejected(bench, capsys):
    """ A tampered image blob yields a rejected response. """
    repo = gitwire.Repository(str(bench.tmp_path / "hand.git"))
    repo.init()
    message = gitproto.encode_request(
        "tester", "aarch64/zynqmp_apu", 1.0,
        [{
            "kind": steps.STEP_IMAGE,
            "path": "t.exe",
            "file": "images/0000-t.exe",
            "digest": image.get_digest(b"expected"),
            "breakpoints": [],
        }])
    tree = repo.make_tree({
        "images": {
            "0000-t.exe": (gitwire.MODE_EXECUTABLE, repo.hash_object(b"other"))
        }
    })
    commit = repo.commit_tree(tree, message)
    repo.push(bench.remote,
              f"{commit}:{gitproto.request_ref('tester', commit)}")

    bench.bridge()
    assert bench.submit("--collect", commit) == cligitrun.EXIT_REJECTED
    assert not _Stub.requests


def test_transient_failure_retries_then_rejects(bench, capsys):
    """ A transient gRPC failure is retried up to the attempt limit. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    _Stub.error = _RpcError(grpc.StatusCode.UNAVAILABLE)

    bridge = cligitbridge.Bridge(
        _arguments(bench, max_attempts=3, response_retention=1e9))
    assert not bridge.tick()
    assert gitproto.response_ref(request_id) not in bench.refs()
    assert not bridge.tick()
    assert gitproto.response_ref(request_id) not in bench.refs()
    assert bridge.tick()
    assert gitproto.response_ref(request_id) in bench.refs()
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_REJECTED
    assert len(_Stub.requests) == 3


def test_permanent_grpc_failure_fails_the_step(bench, capsys):
    """ A non-transient gRPC failure fails the step and is not retried. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    _Stub.error = _RpcError(grpc.StatusCode.INVALID_ARGUMENT)
    bench.bridge()
    assert len(_Stub.requests) == 1
    bench.bridge()
    assert len(_Stub.requests) == 1

    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    commit = bench.refs()[gitproto.response_ref(request_id)]
    payload = gitproto.decode_response(repo.commit_message(commit))
    assert payload["status"] == gitproto.STATUS_COMPLETED
    assert "INVALID_ARGUMENT" in payload["results"][0]["status"]


def test_abandoned_request_is_reaped(bench, capsys):
    """ A request past the retention is removed even without a response. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    _Stub.error = _RpcError(grpc.StatusCode.UNAVAILABLE)
    bench.bridge("--response-retention", "0", "--max-attempts", "1000")
    assert gitproto.request_ref("tester", request_id) not in bench.refs()


def test_answered_pair_is_reaped(bench, capsys):
    """ An uncollected request and response pair is removed after the TTL. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    capsys.readouterr()
    bench.bridge()
    assert bench.refs()
    bench.bridge("--response-retention", "0")
    assert not bench.refs()


def test_wait_timeout(bench):
    """ Waiting without a bridge exits with the timeout status. """
    exe = bench.image("ticker.exe", b"one")
    assert bench.submit("--wait-timeout", "0.05",
                        images=[exe]) == cligitrun.EXIT_TIMEOUT


def test_fail_on_status(bench, capsys):
    """ The fail-on-status option turns an unexpected status into a failure. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    assert bench.submit("--fail-on-status", "success", "--collect",
                        request_id) == cligitrun.EXIT_OK
    capsys.readouterr()

    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    assert bench.submit("--fail-on-status", "FAILED", "--collect",
                        request_id) == cligitrun.EXIT_STATUS


def test_no_steps(bench):
    """ Submitting without steps fails. """
    assert bench.submit() == cligitrun.EXIT_USAGE


def test_an_image_which_cannot_be_stripped(bench, capsys):
    """ An image which cannot be prepared is reported before the push. """
    assert bench.submit("--no-wait",
                        images=[str(bench.tmp_path / "no-such.exe")
                                ]) == cligitrun.EXIT_USAGE
    assert "could not strip" in capsys.readouterr().err
    assert not bench.refs()


_PEER = "/service/some-peer"


def _results(bench, request_id):
    """ Return the result records of the response of the request. """
    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    commit = bench.refs()[gitproto.response_ref(request_id)]
    return gitproto.decode_response(repo.commit_message(commit))["results"]


def _sequence(bench, *extra):
    """ Submit the bus controller then remote terminal sequence. """
    return bench.submit(
        "--no-wait",
        "--action",
        f"{_PEER}:activate:bc:600",
        "--image",
        bench.image("bc.exe", b"bc"),
        *extra,
        "--action",
        f"{_PEER}:activate:rt-4",
        "--image",
        bench.image("rt.exe", b"rt"),
        "--action",
        f"{_PEER}:deactivate",
    )


def test_permanent_grpc_failure_of_an_action(bench, capsys):
    """ A non-transient gRPC failure of an action fails the step. """
    assert bench.submit("--no-wait", "--action",
                        f"{_PEER}:status") == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    _Stub.error = _RpcError(grpc.StatusCode.INVALID_ARGUMENT)
    bench.bridge()

    results = _results(bench, request_id)
    assert results[0]["kind"] == steps.STEP_ACTION
    assert "INVALID_ARGUMENT" in results[0]["status"]


def test_action_and_image_sequence(bench, capsys):
    """ Actions and images run in the order given on the command line. """
    assert _sequence(bench) == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    assert [
        request.action
        if hasattr(request, "action") else os.path.basename(request.path)
        for request in _Stub.requests
    ] == [
        "activate:bc:600", "bc.exe", "activate:rt-4", "rt.exe", "deactivate"
    ]
    results = _results(bench, request_id)
    assert [result["kind"] for result in results] == [
        steps.STEP_ACTION, steps.STEP_IMAGE, steps.STEP_ACTION,
        steps.STEP_IMAGE, steps.STEP_ACTION
    ]
    assert results[0]["uid"] == _PEER
    assert results[0]["status"] == "success: done activate:bc:600"
    assert "file" not in results[0]

    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK
    out = capsys.readouterr()
    assert "output of bc" in out.out
    assert "output of rt" in out.out
    assert f"action 'activate:bc:600' for {_PEER}" in out.err


def test_failed_action_skips_the_remaining_steps(bench, capsys):
    """ A failed action stops the sequence and the rest is reported. """
    _Stub.action_status = {"activate:rt-4": "error: no command for 'rt-4'"}
    _sequence(bench)
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    assert [
        request.action
        if hasattr(request, "action") else os.path.basename(request.path)
        for request in _Stub.requests
    ] == ["activate:bc:600", "bc.exe", "activate:rt-4"]
    results = _results(bench, request_id)
    assert [result["status"] for result in results][2:] == [
        "error: no command for 'rt-4'", steps.STATUS_SKIPPED,
        steps.STATUS_SKIPPED
    ]
    assert results[3]["path"] == bench.image("rt.exe", b"rt")
    assert results[4]["action"] == "deactivate"

    assert bench.submit("--collect", request_id) == cligitrun.EXIT_ACTION
    err = capsys.readouterr().err
    assert "skipped: image" in err
    assert f"skipped: action 'deactivate' for {_PEER}" in err


def test_failed_action_can_be_told_to_continue(bench, capsys):
    """ An action with the continue policy does not stop the sequence. """
    _Stub.action_status = {"activate:bc": "error: nope"}
    bench.submit("--no-wait", "--action", f"{_PEER}:activate:bc",
                 "--continue-on-failure", "--image",
                 bench.image("bc.exe", b"bc"))
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    results = _results(bench, request_id)
    assert [result["status"]
            for result in results] == ["error: nope", "success"]
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_ACTION


def test_failed_image_does_not_stop_the_sequence(bench, capsys):
    """ An image which reports a failure is a result and not a precondition. """
    _Stub.image_status = "error: the test failed"
    bench.submit("--no-wait", "--image", bench.image("a.exe", b"a"), "--image",
                 bench.image("b.exe", b"b"))
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    assert len(_Stub.requests) == 2
    assert steps.STATUS_SKIPPED not in [
        result["status"] for result in _results(bench, request_id)
    ]
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK


def test_image_can_be_told_to_stop_the_sequence(bench, capsys):
    """ An image with the stop policy skips what follows it. """
    _Stub.image_status = "error: the test failed"
    bench.submit("--no-wait", "--image", bench.image("a.exe", b"a"),
                 "--stop-on-failure", "--image", bench.image("b.exe", b"b"))
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    assert len(_Stub.requests) == 1
    results = _results(bench, request_id)
    assert results[1]["status"] == steps.STATUS_SKIPPED
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK


def test_positionals_do_not_mix_with_step_options(bench, capsys):
    """ Positional images have no defined order among the step options. """
    assert bench.submit("--no-wait",
                        "--action",
                        f"{_PEER}:status",
                        images=[bench.image("a.exe",
                                            b"a")]) == cligitrun.EXIT_USAGE
    assert "no defined order" in capsys.readouterr().err


def test_malformed_action_argument(bench, capsys):
    """ An action option which is no uid and action pair fails. """
    assert bench.submit("--no-wait", "--action",
                        "just-a-uid") == cligitrun.EXIT_USAGE
    assert "is no <uid>:<action>" in capsys.readouterr().err


def test_a_rejected_request_runs_no_step(bench):
    """ A request which cannot run does not activate anything first. """
    repo = bench.hand()
    message = gitproto.encode_request(
        "tester", "aarch64/zynqmp_apu", 1.0,
        [{
            "kind": steps.STEP_ACTION,
            "uid": _PEER,
            "action": "activate:bc",
        }, {
            "kind": steps.STEP_IMAGE,
            "path": "t.exe",
            "file": "images/0001-t.exe",
            "digest": image.get_digest(b"expected"),
            "breakpoints": [],
        }])
    tree = repo.make_tree({
        "images": {
            "0001-t.exe": (gitwire.MODE_EXECUTABLE, repo.hash_object(b"other"))
        }
    })
    commit = repo.commit_tree(tree, message)
    bench.push(commit, gitproto.request_ref("tester", commit))

    bench.bridge()
    assert bench.submit("--collect", commit) == cligitrun.EXIT_REJECTED
    assert not _Stub.requests


def test_debug_logs_the_sequence_and_the_git_commands(bench, capsys):
    """ The debug level shows every step and every Git command. """
    _Stub.action_status = {"activate:rt-4": "error: no command for 'rt-4'"}
    _sequence(bench, "--log-level", "DEBUG")
    submitted = capsys.readouterr()
    request_id = submitted.out.strip()
    bench.bridge("--log-level", "DEBUG")
    text = submitted.err + capsys.readouterr().err

    # The submitter has to show what it built and where it went
    assert "git push" in text
    assert gitproto.request_ref("tester", request_id) in text
    assert "activate:bc:600" in text

    # The bridge has to show the outcome of every step, including the
    # skipped ones, and the request it decoded
    assert f"request {request_id} is 'run-steps' from 'tester'" in text
    assert "exit status 0" in text
    assert f"action 'activate:rt-4' for {_PEER}: status 'error:" in text
    assert f"skip step 4 of 5: action 'deactivate' for {_PEER}" in text
    assert "and digest sha256:" in text


def test_a_permanent_step_failure_keeps_the_earlier_results(bench, capsys):
    """ A step which fails permanently does not discard what already ran. """
    _Stub.image_error = _RpcError(grpc.StatusCode.INVALID_ARGUMENT)
    bench.submit("--no-wait", "--action", f"{_PEER}:activate:bc", "--image",
                 bench.image("bc.exe", b"bc"))
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    # The activation happened, so the response has to say so.  Rejecting
    # the request would leave the peer active with an empty transcript.
    results = _results(bench, request_id)
    assert results[0]["status"] == "success: done activate:bc"
    assert results[1]["kind"] == steps.STEP_IMAGE
    assert results[1]["status"].startswith(steps.STATUS_UNREACHED)
    assert "INVALID_ARGUMENT" in results[1]["status"]

    # The image never ran, so its absent status is not a passing run.
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_TRANSPORT


def test_failure_policy_needs_a_preceding_step(bench, capsys):
    """ A failure policy option before any step is a usage error. """
    assert bench.submit("--stop-on-failure", "--image",
                        bench.image("a.exe", b"a")) == cligitrun.EXIT_USAGE
    assert "--stop-on-failure has no preceding step" in capsys.readouterr().err


def test_unknown_remote(bench, tmp_path):
    """ A broken remote yields the Git exit status. """
    exe = bench.image("ticker.exe", b"one")
    assert cligitrun.cligitrun([
        "spectestgitrun", "--remote",
        str(tmp_path / "missing.git"), "--strip", bench.strip, "--nm",
        bench.nm, "--no-wait", exe
    ]) == cligitrun.EXIT_GIT


def _arguments(bench, **overrides):
    values = {
        "remote": bench.remote,
        "work_dir": str(bench.tmp_path / "bridge.git"),
        "server_address": "localhost:50051",
        "poll_interval": 0.01,
        "response_retention": 1e9,
        "max_attempts": 3,
        "max_parallel": 4,
        "once": True,
        "discard": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.fixture(name="signals", autouse=True)
def _signals():
    """ Restore the signal handlers the bridge installs. """
    saved = [(num, signal.getsignal(num))
             for num in (signal.SIGINT, signal.SIGTERM)]
    yield
    for num, handler in saved:
        signal.signal(num, handler)


def test_work_dir_is_reused(bench, capsys, tmp_path):
    """ An explicit work directory is created and kept. """
    exe = bench.image("ticker.exe", b"one")
    work_dir = str(tmp_path / "submitter.git")
    assert bench.submit("--work-dir", work_dir, "--no-wait",
                        images=[exe]) == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    assert os.path.isdir(os.path.join(work_dir, "objects"))
    assert gitwire.Repository(work_dir).commit_message(request_id)


def test_foreign_references_are_ignored(bench, capsys):
    """ References which are not well formed requests do not stop a tick. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    request_id = capsys.readouterr().out.strip()

    repo = bench.hand()
    other = repo.commit_tree(repo.make_tree({}), "unrelated\n")
    bench.push(other, f"{gitproto.REQUESTS_PREFIX}/without-an-identifier")
    bench.push(other, f"{gitproto.REQUESTS_PREFIX}/tester/not-the-commit")
    bench.push(other, f"{gitproto.RESPONSES_PREFIX}/nested/identifier")
    bench.push(other, f"{gitproto.REF_PREFIX}/neither-requests-nor-responses")

    assert bench.bridge() == 0
    assert gitproto.response_ref(request_id) in bench.refs()
    assert len(_Stub.requests) == 1


def test_missing_image_blob_is_rejected(bench):
    """ A request naming a file which is not in its commit is rejected. """
    repo = bench.hand()
    message = gitproto.encode_request(
        "tester", "aarch64/zynqmp_apu", 1.0,
        [{
            "kind": steps.STEP_IMAGE,
            "path": "t.exe",
            "file": "images/0000-missing.exe",
            "digest": image.get_digest(b"whatever"),
            "breakpoints": [],
        }])
    commit = repo.commit_tree(repo.make_tree({}), message)
    bench.push(commit, gitproto.request_ref("tester", commit))

    bench.bridge()
    assert bench.submit("--collect", commit) == cligitrun.EXIT_REJECTED
    assert not _Stub.requests


def test_refused_deletion_is_logged(bench, capsys):
    """ A failing reference deletion does not abort the bridge. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()
    bench.deny_deletions()
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    bridge._delete(gitproto.request_ref("tester", request_id))
    assert "could not delete" in capsys.readouterr().err
    assert gitproto.request_ref("tester", request_id) in bench.refs()


def test_stop_between_requests(bench, capsys):
    """ A tick which is asked to stop does not start the next request. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    capsys.readouterr()
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.stop = True
    bridge.tick()
    assert not _Stub.requests
    assert not [ref for ref in bench.refs() if "responses" in ref]


def test_run_logs_git_errors(bench, tmp_path, caplog):
    """ A broken remote is logged instead of crashing the loop. """
    bridge = cligitbridge.Bridge(
        _arguments(bench, remote=str(tmp_path / "missing.git")))
    bridge.run()
    assert "ls-remote" in caplog.text


def test_run_polls_until_signalled(bench, monkeypatch, capsys):
    """ The loop polls on its interval and stops on a signal. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    capsys.readouterr()
    ticks = []

    def _poll(self):
        ticks.append(self)
        if len(ticks) > 1:
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(cligitbridge.Bridge, "_poll", _poll)
    assert cligitbridge.cligitbridge([
        "spectestgitbridge", "--remote", bench.remote, "--work-dir",
        str(bench.tmp_path / "bridge.git"), "--poll-interval", "0.05"
    ]) == 0
    assert len(ticks) == 2


def test_tick_reports_answered_requests(bench, capsys):
    """ A tick tells whether it answered a request. """
    bridge = cligitbridge.Bridge(_arguments(bench))
    assert not bridge.tick()
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    capsys.readouterr()
    assert bridge.tick()
    assert not bridge.tick()


def test_tick_reports_rejected_requests(bench):
    """ A rejected request counts as answered. """
    repo = bench.hand()
    commit = repo.commit_tree(repo.make_tree({}), "not a request at all\n")
    repo.push(bench.remote,
              f"{commit}:{gitproto.request_ref('tester', commit)}")
    assert cligitbridge.Bridge(_arguments(bench)).tick()
    assert gitproto.response_ref(commit) in bench.refs()


def test_run_polls_at_once_after_an_answer(bench, monkeypatch):
    """ The loop skips the wait after a poll which answered a request. """
    answers = [True, True, False, False]
    events = []

    def _poll(self):
        answered = answers.pop(0)
        events.append(f"poll {answered}")
        self.answered = answered
        self.stop = not answers

    def _collect(_self, timeout):
        if timeout and not events[-1].startswith("wait"):
            events.append("wait")
        return False

    monkeypatch.setattr(cligitbridge.Bridge, "_poll", _poll)
    monkeypatch.setattr(cligitbridge.Bridge, "_collect", _collect)
    cligitbridge.Bridge(_arguments(bench, once=False,
                                   poll_interval=0.01)).run()
    assert events == [
        "poll True", "poll True", "poll False", "wait", "poll False"
    ]


def test_malformed_response_is_reported(bench, capsys):
    """ A response which is not protocol conformant fails the collection. """
    repo = bench.hand()
    commit = repo.commit_tree(repo.make_tree({}), "not a response at all\n")
    bench.push(commit, gitproto.response_ref(commit))
    assert bench.submit("--collect", commit) == cligitrun.EXIT_GIT


def test_missing_output_blob_and_cleanup_failure(bench, capsys):
    """ A result without its output file prints nothing and cleans up. """
    repo = bench.hand()
    message = gitproto.encode_response(
        "a" * 40, gitproto.STATUS_COMPLETED,
        [{
            "kind": steps.STEP_IMAGE,
            "path": "t.exe",
            "file": "output/0000-gone.out",
            "status": "success",
            "load_duration_in_seconds": 1.0,
            "execution_duration_in_seconds": 2.0,
        }])
    commit = repo.commit_tree(repo.make_tree({}), message)
    bench.push(commit, gitproto.response_ref(commit))
    bench.deny_deletions()
    assert bench.submit("--collect", commit) == cligitrun.EXIT_OK
    assert "could not delete" in capsys.readouterr().err


def test_unpushable_response_is_retried(bench, capsys):
    """ A response which cannot be pushed counts as a failed attempt. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()
    bench.deny_responses()

    bridge = cligitbridge.Bridge(_arguments(bench, max_attempts=1))
    bridge.tick()
    assert gitproto.response_ref(request_id) not in bench.refs()
    assert "could not answer" in capsys.readouterr().err
    assert len(_Stub.requests) == 1


def test_response_of_another_bridge_is_accepted(bench, capsys):
    """ Losing the race to answer is not a failure. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()
    repo = bench.hand()
    other = repo.commit_tree(
        repo.make_tree({}),
        gitproto.encode_response(request_id, gitproto.STATUS_REJECTED, [],
                                 "answered by someone else"))
    bench.push(other, gitproto.response_ref(request_id))

    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.attempts[request_id] = 1
    # pylint: disable=protected-access
    assert bridge._publish(request_id, gitproto.STATUS_COMPLETED, [], None)
    assert request_id not in bridge.attempts
    assert "already answered" in capsys.readouterr().err
    assert bench.refs()[gitproto.response_ref(request_id)] == other


def test_unreadable_commit_time_is_zero(bench, caplog):
    """ A commit the bridge cannot read is treated as ancient. """
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    assert bridge._age("0" * 40) == 0.0
    assert "could not read the time" in caplog.text


def test_vanished_request_fails_fast(bench):
    """ Collecting a request which does not exist does not wait. """
    started = time.monotonic()
    assert bench.submit("--collect", "0" * 40) == cligitrun.EXIT_MISSING
    assert time.monotonic() - started < 5.0


def test_answered_check_survives_a_broken_remote(bench, tmp_path):
    """ An unreachable remote does not claim the request is answered. """
    bridge = cligitbridge.Bridge(
        _arguments(bench, remote=str(tmp_path / "missing.git")))
    # pylint: disable=protected-access
    assert bridge._is_answered("0" * 40) is False


def test_wait_step_delays_the_sequence(bench, capsys):
    """ A wait step delays the bridge and reports what it waited. """
    exe = bench.image("ticker.exe", b"one")
    assert bench.submit("--no-wait", "--image", exe, "--wait",
                        "0.05") == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()

    begin = time.monotonic()
    bench.bridge()
    assert time.monotonic() - begin >= 0.05

    results = _results(bench, request_id)
    assert [result["kind"]
            for result in results] == [steps.STEP_IMAGE, steps.STEP_WAIT]
    assert results[1]["seconds"] == 0.05
    assert results[1]["waited_in_seconds"] >= 0.05
    assert results[1]["status"] == steps.ACTION_SUCCESS

    assert bench.submit("--collect", request_id) == cligitrun.EXIT_OK
    assert "wait of 0.05 seconds -> waited" in capsys.readouterr().err


def test_wait_step_keeps_its_place_in_the_sequence(bench, capsys):
    """ A wait runs where the command line puts it. """
    assert bench.submit("--no-wait", "--wait", "0", "--action",
                        f"{_PEER}:status", "--wait", "0") == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    assert [result["kind"] for result in _results(bench, request_id)
            ] == [steps.STEP_WAIT, steps.STEP_ACTION, steps.STEP_WAIT]


def test_wait_step_is_skipped_after_a_failed_action(bench, capsys):
    """ A wait after a failed action does not delay the bridge. """
    _Stub.action_status = {"status": "error: no such agent"}
    assert bench.submit("--no-wait", "--action", f"{_PEER}:status", "--wait",
                        "30") == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    bench.bridge()

    results = _results(bench, request_id)
    assert results[1]["kind"] == steps.STEP_WAIT
    assert results[1]["status"] == steps.STATUS_SKIPPED

    # The skipped result still shows what the step would have waited.
    assert results[1]["seconds"] == 30.0
    assert bench.submit("--collect", request_id) == cligitrun.EXIT_ACTION
    assert "skipped: wait of 30.0 seconds" in capsys.readouterr().err


def test_wait_step_stops_with_the_bridge(bench, capsys, monkeypatch):
    """ A stop during a wait leaves the request pending and un-attempted. """
    assert bench.submit("--no-wait", "--wait", "3600") == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()

    # The bridge installs the handler which stops it, so signal it for real
    # instead of reaching into the instance.
    def _signal_the_bridge(_seconds):
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(steps.time, "sleep", _signal_the_bridge)
    assert bench.bridge() == 0

    # No response and no attempt, so the next run of the bridge picks it up.
    assert gitproto.response_ref(request_id) not in bench.refs()
    assert "stays pending" in capsys.readouterr().err


def test_wait_which_is_no_number(bench):
    """ A wait which is no number is reported before anything is pushed. """
    assert bench.submit("--no-wait", "--wait", "soon") == cligitrun.EXIT_USAGE
    assert not bench.refs()


def test_wait_which_is_not_finite(bench):
    """ A wait which is not finite is reported. """
    assert bench.submit("--no-wait", "--wait", "inf") == cligitrun.EXIT_USAGE
    assert bench.submit("--no-wait", "--wait", "-1") == cligitrun.EXIT_USAGE
    assert not bench.refs()


@pytest.mark.parametrize("seconds, reason", [
    ("soon", "no 'seconds' number"),
    (True, "no 'seconds' number"),
    (float("inf"), "no finite non-negative 'seconds'"),
    (-1.0, "no finite non-negative 'seconds'"),
])
def test_wait_of_a_crafted_request_is_rejected(bench, seconds, reason):
    """
    A wait which the bridge cannot honour rejects the request.  The submitter
    refuses such a wait, so only a hand crafted request carries one.
    """
    hand = bench.hand()
    request_steps = [{"kind": steps.STEP_WAIT, "seconds": seconds}]
    message = gitproto.encode_request("tester", "aarch64/zynqmp_apu", 180.0,
                                      request_steps)
    commit = hand.commit_tree(hand.make_tree({}), message)
    bench.push(commit, gitproto.request_ref("tester", commit))
    bench.bridge()

    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    response = bench.refs()[gitproto.response_ref(commit)]
    payload = gitproto.decode_response(repo.commit_message(response))
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert reason in payload["reason"]


def test_the_waits_may_outlast_the_wait_timeout(bench, capsys):
    """ Waits which are longer than the response wait are reported. """
    assert bench.submit("--wait-timeout", "0.05", "--wait", "0", "--wait",
                        "0.2") == cligitrun.EXIT_TIMEOUT
    assert "longer than the wait timeout" in capsys.readouterr().err


def _discarded(bench, request_id):
    """ Return the response payload of the discarded request. """
    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    commit = bench.refs()[gitproto.response_ref(request_id)]
    return gitproto.decode_response(repo.commit_message(commit))


def test_discard_rejects_the_queue(bench, capsys):
    """ Every queued request is answered with a rejected response. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    first = capsys.readouterr().out.strip()
    bench.submit("--no-wait", images=[bench.image("b.exe", b"b")])
    second = capsys.readouterr().out.strip()

    assert bench.discard() == EXIT_OK
    assert "discarded 2 of 2 queued requests" in capsys.readouterr().err
    for request_id in (first, second):
        payload = _discarded(bench, request_id)
        assert payload["status"] == gitproto.STATUS_REJECTED
        assert payload[
            "reason"] == "the operator discarded all queued requests"
        assert bench.submit("--collect", request_id) == cligitrun.EXIT_REJECTED


def test_discard_touches_no_object_and_no_server(bench, capsys):
    """ The discard neither fetches the queue nor reaches the server. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()

    assert bench.discard() == EXIT_OK
    assert not _Stub.requests
    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    with pytest.raises(gitwire.GitError):
        repo.commit_message(request_id)


def test_discard_of_an_empty_queue(bench, capsys):
    """ A discard without a queued request reports what it did. """
    assert bench.discard() == EXIT_OK
    assert "discarded 0 of 0 queued requests" in capsys.readouterr().err


def test_discard_leaves_an_answered_request(bench, capsys):
    """ A request which has a response is no longer queued. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()
    bench.bridge()
    answer = bench.refs()[gitproto.response_ref(request_id)]

    assert bench.discard() == EXIT_OK
    assert "discarded 0 of 0 queued requests" in capsys.readouterr().err
    assert bench.refs()[gitproto.response_ref(request_id)] == answer


def test_discard_reports_a_refused_response(bench, capsys):
    """ A request whose response is refused survives the discard. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    capsys.readouterr()
    bench.deny_responses()

    assert bench.discard() == EXIT_TRANSPORT
    assert "discarded 0 of 1 queued requests" in capsys.readouterr().err


def test_discard_reports_a_broken_remote(bench, tmp_path, capsys):
    """ A remote which cannot be listed fails the discard. """
    assert cligitbridge.cligitbridge([
        "spectestgitbridge", "--remote",
        str(tmp_path / "missing.git"), "--work-dir",
        str(tmp_path / "bridge.git"), "--discard"
    ]) == EXIT_TRANSPORT
    assert "ls-remote" in capsys.readouterr().err


def test_discard_stops_between_requests(bench, capsys):
    """ A discard which is asked to stop leaves the queue alone. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    bench.submit("--no-wait", images=[bench.image("b.exe", b"b")])
    capsys.readouterr()
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.stop = True

    # pylint: disable=protected-access
    assert cligitbridge._discard(bridge) == EXIT_INTERRUPTED
    assert "discarded 0 of 2 queued requests" in capsys.readouterr().err
    assert not [ref for ref in bench.refs() if "responses" in ref]


def test_discard_wins_over_once(bench, capsys):
    """ A discard next to --once discards and runs no step. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    request_id = capsys.readouterr().out.strip()

    assert bench.bridge("--discard") == EXIT_OK
    assert not _Stub.requests
    assert _discarded(bench, request_id)["status"] == gitproto.STATUS_REJECTED


def _client(bench, monkeypatch):
    """
    Return a client whose response waits run one bridge tick.
    """
    monkeypatch.setattr(gitclient.time, "sleep",
                        lambda _seconds: bench.bridge())
    repo = gitwire.Repository(str(bench.tmp_path / "client.git"))
    repo.init()
    return gitclient.Client(repo, bench.remote, "tester", 10.0, 0.0)


def test_client_describes_the_target(bench, monkeypatch):
    """ A describe target request returns the description of the server. """
    client = _client(bench, monkeypatch)
    assert client.describe_target(
        "aarch64/zynqmp_apu") == "description of aarch64/zynqmp_apu"
    assert _Stub.requests[0].target_id == "aarch64/zynqmp_apu"
    assert not bench.refs()


def test_client_runs_the_steps(bench, monkeypatch):
    """ The run steps of the client return the results with the outputs. """
    client = _client(bench, monkeypatch)
    results = client.run_steps("aarch64/zynqmp_apu", 5.0,
                               [{
                                   "kind": steps.STEP_IMAGE,
                                   "path": "a/t.exe",
                                   "digest": image.get_digest(b"abc"),
                                   "breakpoints": [0x1000],
                               }], {0: b"abc"})
    assert len(results) == 1
    assert results[0]["status"] == "success"
    assert results[0]["output"] == b"output of abc"
    assert _Stub.requests[0].execution_timeout_in_seconds == 5.0
    assert not bench.refs()


def test_client_collects_submitted_requests(bench, monkeypatch):
    """ A client keeps two requests on the remote and collects both. """
    client = _client(bench, monkeypatch)
    request_ids = [
        client.submit_run_steps("aarch64/zynqmp_apu", 5.0,
                                [{
                                    "kind": steps.STEP_IMAGE,
                                    "path": f"a/{name}.exe",
                                    "digest": image.get_digest(name),
                                    "breakpoints": [],
                                }], {0: name}) for name in (b"a", b"b")
    ]
    assert [
        client.collect_run_steps(request_id)[0]["output"]
        for request_id in request_ids
    ] == [b"output of a", b"output of b"]
    assert len(_Stub.requests) == 2
    assert not bench.refs()


def test_client_withdraws_a_request_without_response(bench, monkeypatch):
    """ A wait timeout deletes the request reference of the remote. """
    monkeypatch.setattr(gitclient.time, "sleep", lambda _seconds: None)
    with gitclient.repository() as repo:
        with pytest.raises(gitclient.WaitTimeout, match="no response"):
            gitclient.Client(repo, bench.remote, "tester", 0.0,
                             0.0).describe_target("t")
    assert not bench.refs()
    assert not _Stub.requests


def test_client_raises_a_rejection(bench, monkeypatch):
    """ A permanent describe failure rejects the request. """
    client = _client(bench, monkeypatch)
    _Stub.error = _RpcError(grpc.StatusCode.NOT_FOUND)
    with pytest.raises(gitclient.Rejected, match="NOT_FOUND"):
        client.describe_target("t")
    assert not bench.refs()


def test_transient_describe_failure_is_retried(bench, capsys):
    """ A transient describe failure counts an attempt. """
    hand = bench.hand()
    request_id = gitclient.Client(hand, bench.remote,
                                  "tester").submit_describe_target("t")
    _Stub.error = _RpcError(grpc.StatusCode.UNAVAILABLE)
    bridge = cligitbridge.Bridge(
        _arguments(bench, max_attempts=2, response_retention=1e9))
    bridge.tick()
    assert gitproto.response_ref(request_id) not in bench.refs()
    _Stub.error = None
    bridge.tick()
    assert gitproto.response_ref(request_id) in bench.refs()


def test_describe_target_goes_first(bench, capsys):
    """ A describe target request overtakes an older run request. """
    exe = bench.image("ticker.exe", b"one")
    bench.submit("--no-wait", images=[exe])
    capsys.readouterr()
    gitclient.Client(bench.hand(), bench.remote,
                     "tester").submit_describe_target("t")
    bench.bridge()
    assert [type(request).__name__ for request in _Stub.requests
            ] == ["GRPCDescribeTargetRequest", "GRPCRunImageRequest"]


def test_describe_target_without_target_is_rejected(bench):
    """ A describe target request needs a target string. """
    hand = bench.hand()
    message = gitproto.encode_message(
        "spectest: bogus", "--- spectest-request ---", {
            "version": gitproto.VERSION,
            "kind": gitproto.KIND_DESCRIBE_TARGET,
        })
    commit = hand.commit_tree(hand.make_tree({}), message)
    bench.push(commit, gitproto.request_ref("tester", commit))
    bench.bridge()
    assert _discarded(bench, commit)["status"] == gitproto.STATUS_REJECTED
    assert not _Stub.requests


def test_unreadable_request_is_sorted_as_a_run(bench):
    """ A request without a payload block is rejected as before. """
    hand = bench.hand()
    commit = hand.commit_tree(hand.make_tree({}), "garbage\n")
    bench.push(commit, gitproto.request_ref("tester", commit))
    bench.bridge()
    assert _discarded(bench, commit)["status"] == gitproto.STATUS_REJECTED


def test_description_must_be_a_string(bench, monkeypatch):
    """ A describe response without a description is malformed. """
    hand = bench.hand()

    def _answer(_seconds):
        refs = bench.refs()
        request_id = next(iter(refs)).rpartition("/")[2]
        commit = hand.commit_tree(
            hand.make_tree({}),
            gitproto.encode_response(request_id, gitproto.STATUS_COMPLETED,
                                     []))
        bench.push(commit, gitproto.response_ref(request_id))

    monkeypatch.setattr(gitclient.time, "sleep", _answer)
    with gitclient.repository() as repo:
        with pytest.raises(gitproto.ProtocolError, match="description"):
            gitclient.Client(repo, bench.remote, "tester", 10.0,
                             0.0).describe_target("t")


def test_identical_requests_get_different_identifiers(bench):
    """ The nonce separates two identical submissions of one second. """
    client = gitclient.Client(bench.hand(), bench.remote, "tester")
    first = client.submit_describe_target("t")
    second = client.submit_describe_target("t")
    assert first != second
    assert len(bench.refs()) == 2


def test_withdrawn_request_is_skipped(bench, capsys, monkeypatch):
    """ A request withdrawn while an earlier one runs does not run. """
    bench.submit("--no-wait", images=[bench.image("a.exe", b"a")])
    bench.submit("--no-wait", images=[bench.image("b.exe", b"b")])
    first, second = capsys.readouterr().out.split()
    client = gitclient.Client(bench.hand(), bench.remote, "tester")
    run_image = _Stub.request_run_image

    def _withdraw_the_other(self, request, timeout=None, metadata=()):
        if not _Stub.requests:
            other = second if request.path.endswith("a.exe") else first
            client.cleanup(other)
        return run_image(self, request, timeout, metadata)

    monkeypatch.setattr(_Stub, "request_run_image", _withdraw_the_other)
    bench.bridge()
    assert len(_Stub.requests) == 1
    assert len(bench.refs()) == 2


def _read_log_payload(**overrides):
    payload = {
        "version": gitproto.VERSION,
        "kind": gitproto.KIND_READ_LOG,
        "begin_time": 0.0,
        "end_time": 0.0,
        "request_id": "",
        "max_records": 0,
    }
    payload.update(overrides)
    return payload


def _log_text(logs, source):
    for entry in logs:
        if entry["source"] == source:
            return entry["output"].decode("utf-8")
    raise AssertionError(source)


def test_calls_carry_the_request_id(bench, capsys):
    """ Each call of a request carries its identifier as metadata. """
    bench.submit("--no-wait", "--action=/switch/a:status", "--image",
                 bench.image("t.exe", b"t"))
    request_id = capsys.readouterr().out.strip()
    gitclient.Client(bench.hand(), bench.remote,
                     "tester").submit_describe_target("t")
    bench.bridge()
    assert len(_Stub.metadata) == 3
    assert _Stub.metadata[1] == ((logring.REQUEST_ID_METADATA, request_id), )
    assert _Stub.metadata[2] == ((logring.REQUEST_ID_METADATA, request_id), )
    assert _Stub.metadata[0][0][0] == logring.REQUEST_ID_METADATA
    assert _Stub.metadata[0][0][1] != request_id


def test_read_log_selects_the_records_of_a_request(bench, monkeypatch, caplog):
    """
    The bridge tags its records with the request which it processes, and a
    read log request selects them by a prefix of the identifier.
    """
    caplog.set_level(logging.INFO)
    hand = bench.hand()
    request_id = gitclient.Client(hand, bench.remote,
                                  "tester").submit_describe_target("t")
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.tick()
    _Stub.log_lines = ["a record of the server"]
    _Stub.requests = []
    monkeypatch.setattr(gitclient.time, "sleep",
                        lambda _seconds: bridge.tick())
    logs = gitclient.Client(hand, bench.remote, "tester", 10.0,
                            0.0).read_log(request_id=request_id[:12])
    assert [entry["source"] for entry in logs] == [
        cligitbridge.LOG_SOURCE_BRIDGE, cligitbridge.LOG_SOURCE_SERVER
    ]
    text = _log_text(logs, cligitbridge.LOG_SOURCE_BRIDGE)
    assert f"responded to {request_id}" in text
    assert "tick:" not in text
    assert _log_text(
        logs, cligitbridge.LOG_SOURCE_SERVER) == ("a record of the server\n")
    assert logs[1]["records"] == 1
    assert _Stub.requests[0].request_id == request_id[:12]
    assert len(bench.refs()) == 2


def test_read_log_goes_first(bench, capsys):
    """ A read log request overtakes an older run request. """
    bench.submit("--no-wait", images=[bench.image("ticker.exe", b"one")])
    capsys.readouterr()
    gitclient.Client(bench.hand(), bench.remote,
                     "tester").submit_read_log(0.0, 0.0, "", 0)
    bench.bridge()
    assert [type(request).__name__ for request in _Stub.requests
            ] == ["GRPCLogRequest", "GRPCRunImageRequest"]


def _gitlog(bench, *extra):
    return cligitlog.cligitlog([
        "spectestgitlog", "--remote", bench.remote, "--submitter", "tester",
        "--poll-interval", "0.01", "--wait-timeout", "10", *extra
    ])


def test_gitlog_prints_the_records(bench, monkeypatch, capsys):
    """ The command prints the records of each source and the omissions. """
    monkeypatch.setattr(gitclient.time, "sleep",
                        lambda _seconds: bench.bridge())
    _Stub.log_lines = ["first", "second"]
    _Stub.log_omitted = 7
    assert _gitlog(bench, "--since", "2026-11-17T01:00:00+01:00", "--until",
                   "2026-11-17T02:00:00+01:00", "--max-records",
                   "2") == EXIT_OK
    captured = capsys.readouterr()
    assert "--- spectestserver ---\nfirst\nsecond\n" in captured.out
    assert "--- spectestgitbridge ---" in captured.out
    assert "spectestserver: the record limit omitted 7 records" in (
        captured.err)
    request = _Stub.requests[0]
    assert request.begin_time == 1794873600.0
    assert request.end_time == 1794877200.0
    assert request.max_records == 2


def test_gitlog_reports_an_unreachable_server(bench, monkeypatch, capsys):
    """ A server which does not answer leaves the records of the bridge. """
    monkeypatch.setattr(gitclient.time, "sleep",
                        lambda _seconds: bench.bridge())
    _Stub.log_error = _RpcError(grpc.StatusCode.UNAVAILABLE)
    assert _gitlog(bench) == EXIT_TRANSPORT
    captured = capsys.readouterr()
    assert "--- spectestgitbridge ---" in captured.out
    assert "spectestserver: StatusCode.UNAVAILABLE" in captured.err


def test_gitlog_without_a_bridge(bench, monkeypatch, capsys):
    """ A request without a response in time ends with the timeout. """
    monkeypatch.setattr(gitclient.time, "sleep", lambda _seconds: None)
    assert _gitlog(bench, "--wait-timeout", "0") == EXIT_TIMEOUT
    assert not bench.refs()


def test_gitlog_of_a_rejected_request(bench, monkeypatch):
    """ A rejected read log request ends with the rejection exit code. """
    monkeypatch.setattr(gitclient.time, "sleep",
                        lambda _seconds: bench.discard())
    assert _gitlog(bench) == EXIT_REJECTED


def test_gitlog_of_a_vanished_request(bench, monkeypatch):
    """ A request which vanished ends with the missing exit code. """

    def _vanish(_seconds):
        for ref in bench.refs():
            gitwire.Repository(bench.remote).delete_remote_ref(
                bench.remote, ref)

    monkeypatch.setattr(gitclient.time, "sleep", _vanish)
    assert _gitlog(bench) == EXIT_MISSING


def _respond(bench, request_id, payload):
    """ Push a hand crafted response to the request. """
    repo = bench.hand()
    message = gitproto.encode_message("spectest: crafted",
                                      "--- spectest-response ---", payload)
    commit = repo.commit_tree(repo.make_tree({}), message)
    bench.push(commit, gitproto.response_ref(request_id))


@pytest.mark.parametrize("logs", [None, ["no mapping"]])
def test_gitlog_of_a_malformed_response(bench, monkeypatch, logs):
    """ A response without a list of log mappings is a protocol error. """
    payload = {
        "version": gitproto.VERSION,
        "status": gitproto.STATUS_COMPLETED,
        "results": [],
    }
    if logs is not None:
        payload["logs"] = logs

    def _answer(_seconds):
        for ref in bench.refs():
            if ref.startswith(gitproto.REQUESTS_PREFIX):
                _respond(bench, gitproto.split_request_ref(ref)[1], payload)

    monkeypatch.setattr(gitclient.time, "sleep", _answer)
    assert _gitlog(bench) == EXIT_TRANSPORT


@pytest.mark.parametrize("overrides, reason", [
    ({
        "begin_time": True
    }, "'begin_time' number"),
    ({
        "end_time": "now"
    }, "'end_time' number"),
    ({
        "request_id": 7
    }, "'request_id' string"),
    ({
        "max_records": -1
    }, "'max_records' integer"),
    ({
        "max_records": False
    }, "'max_records' integer"),
])
def test_malformed_read_log_is_rejected(bench, overrides, reason):
    """ A read log request needs a valid selection. """
    hand = bench.hand()
    message = gitproto.encode_message("spectest: bogus",
                                      "--- spectest-request ---",
                                      _read_log_payload(**overrides))
    commit = hand.commit_tree(hand.make_tree({}), message)
    bench.push(commit, gitproto.request_ref("tester", commit))
    bench.bridge()
    payload = _discarded(bench, commit)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert reason in payload["reason"]
    assert not _Stub.requests


class _Recorder:
    """ Records the order and the overlap of the image runs of the stub. """

    def __init__(self, monkeypatch, hold=0.05, hook=None):
        self.events = []
        self.active = 0
        self.most = 0
        self.lock = threading.Lock()
        run_image = _Stub.request_run_image

        def _run(stub, request, timeout=None, metadata=()):
            name = os.path.basename(request.path)
            with self.lock:
                self.events.append(("start", name))
                self.active += 1
                self.most = max(self.most, self.active)
            try:
                if hook is not None:
                    hook(name)
                time.sleep(hold)
                return run_image(stub, request, timeout, metadata)
            finally:
                with self.lock:
                    self.active -= 1
                    self.events.append(("end", name))

        monkeypatch.setattr(_Stub, "request_run_image", _run)

    def index(self, event, name):
        """ Return the position of the event of the image. """
        return self.events.index((event, name))


def _submit_to(bench, capsys, target, name, *extra):
    """ Submit one image to the target and return the request identifier. """
    assert bench.submit("--no-wait", "--target", target, *extra, "--image",
                        bench.image(name, name.encode())) == cligitrun.EXIT_OK
    return capsys.readouterr().out.strip()


def _at(monkeypatch, offset):
    """ Give the commits which follow a time relative to now. """
    monkeypatch.setenv("GIT_COMMITTER_DATE",
                       f"@{int(time.time()) + offset} +0000")


def _payload(bench, request_id):
    """ Return the payload of the response of the request. """
    repo = gitwire.Repository(str(bench.tmp_path / "bridge.git"))
    commit = bench.refs()[gitproto.response_ref(request_id)]
    return gitproto.decode_response(repo.commit_message(commit))


def test_targets_run_in_parallel(bench, capsys, monkeypatch):
    """ The requests of two targets run at the same time. """
    meet = threading.Barrier(2, timeout=10.0)
    _Recorder(monkeypatch, hook=lambda _name: meet.wait())
    first = _submit_to(bench, capsys, "t/a", "a.exe")
    second = _submit_to(bench, capsys, "t/b", "b.exe")
    assert bench.bridge() == EXIT_OK
    for request_id in (first, second):
        assert _payload(bench,
                        request_id)["status"] == gitproto.STATUS_COMPLETED


def test_one_target_runs_in_order(bench, capsys, monkeypatch):
    """ The requests of one target run one after the other by age. """
    recorder = _Recorder(monkeypatch)
    _at(monkeypatch, -2)
    _submit_to(bench, capsys, "t/a", "a.exe")
    _at(monkeypatch, -1)
    _submit_to(bench, capsys, "t/a", "b.exe")
    bench.bridge()
    assert recorder.most == 1
    assert recorder.index("end", "a.exe") < recorder.index("start", "b.exe")


def test_max_parallel_limits_the_runs(bench, capsys, monkeypatch):
    """ No more requests run at once than the limit allows. """
    recorder = _Recorder(monkeypatch, hold=0.2)
    for name in ("a", "b", "c"):
        _submit_to(bench, capsys, f"t/{name}", f"{name}.exe")
    bench.bridge("--max-parallel", "2")
    assert recorder.most == 2
    assert len(_Stub.requests) == 3


def test_max_parallel_must_be_positive(bench):
    """ A limit below one is a usage error. """
    with pytest.raises(SystemExit):
        bench.bridge("--max-parallel", "0")


def test_sequence_with_an_action_runs_alone(bench, capsys, monkeypatch):
    """
    A request with an action step waits for the older run and holds back the
    younger one of another target.
    """
    recorder = _Recorder(monkeypatch)
    _at(monkeypatch, -3)
    _submit_to(bench, capsys, "t/a", "a.exe")
    _at(monkeypatch, -2)
    _submit_to(bench, capsys, "t/b", "b.exe", "--action", f"{_PEER}:status")
    _at(monkeypatch, -1)
    _submit_to(bench, capsys, "t/c", "c.exe")
    bench.bridge()
    assert recorder.most == 1
    assert recorder.index("end", "a.exe") < recorder.index("start", "b.exe")
    assert recorder.index("end", "b.exe") < recorder.index("start", "c.exe")


def test_sequence_with_an_action_starts_when_idle(bench, capsys, monkeypatch):
    """ A request which runs alone starts at once if nothing runs. """
    recorder = _Recorder(monkeypatch)
    _at(monkeypatch, -2)
    _submit_to(bench, capsys, "t/b", "b.exe", "--wait", "0")
    _at(monkeypatch, -1)
    _submit_to(bench, capsys, "t/c", "c.exe")
    bench.bridge()
    assert recorder.index("end", "b.exe") < recorder.index("start", "c.exe")


def test_discard_request_rejects_the_older_queue(bench, capsys, monkeypatch):
    """ A discard request rejects every request which is not younger. """
    older = _submit_to(bench, capsys, "t/a", "a.exe")
    describe = gitclient.Client(bench.hand(), bench.remote,
                                "tester").submit_describe_target("t/a")
    discard = gitclient.Client(bench.hand(), bench.remote,
                               "operator").submit_discard()
    _at(monkeypatch, 60)
    younger = _submit_to(bench, capsys, "t/a", "b.exe")
    bench.bridge()

    for request_id in (older, describe):
        payload = _payload(bench, request_id)
        assert payload["status"] == gitproto.STATUS_REJECTED
        assert discard in payload["reason"]
        assert "'operator'" in payload["reason"]
    payload = _payload(bench, discard)
    assert payload["status"] == gitproto.STATUS_COMPLETED
    assert payload["kind"] == gitproto.KIND_DISCARD
    assert payload["discarded"] == 2
    assert _payload(bench, younger)["status"] == gitproto.STATUS_COMPLETED
    assert len(_Stub.requests) == 1


def _gate(monkeypatch):
    """ Hold the first image run until the event is set. """
    release = threading.Event()
    entered = threading.Event()

    def _hook(name):
        if name == "a.exe":
            entered.set()
            assert release.wait(10.0)

    _Recorder(monkeypatch, hold=0.0, hook=_hook)
    return entered, release


def _drain(bridge):
    while bridge.running:
        bridge._collect(None)  # pylint: disable=protected-access


def _three_images(bench, capsys):
    assert bench.submit("--no-wait",
                        images=[
                            bench.image("a.exe", b"a"),
                            bench.image("b.exe", b"b"),
                            bench.image("c.exe", b"c")
                        ]) == cligitrun.EXIT_OK
    return capsys.readouterr().out.strip()


def test_discard_stops_a_running_request(bench, capsys, monkeypatch):
    """ A running request stops at the next step boundary. """
    entered, release = _gate(monkeypatch)
    request_id = _three_images(bench, capsys)
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._poll()  # pylint: disable=protected-access
    assert entered.wait(10.0)
    client = gitclient.Client(bench.hand(), bench.remote, "operator")
    _at(monkeypatch, 0)
    discard = client.submit_discard(running=True)
    _at(monkeypatch, 1)
    again = client.submit_discard(running=True)
    bridge._poll()  # pylint: disable=protected-access
    release.set()
    _drain(bridge)

    # The second discard finds the request stopped already.
    assert _payload(bench, again)["discarded"] == 0
    payload = _payload(bench, request_id)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert discard in payload["reason"]
    assert [result["status"] for result in payload["results"]
            ] == ["success", "unreached: discarded", steps.STATUS_SKIPPED]
    assert _payload(bench, discard)["discarded"] == 1
    assert len(_Stub.requests) == 1


def test_discard_of_the_queue_lets_a_run_finish(bench, capsys, monkeypatch):
    """ A discard without the running requests leaves a run alone. """
    entered, release = _gate(monkeypatch)
    request_id = _three_images(bench, capsys)
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._poll()  # pylint: disable=protected-access
    assert entered.wait(10.0)
    discard = gitclient.Client(bench.hand(), bench.remote,
                               "operator").submit_discard()
    bridge._poll()  # pylint: disable=protected-access
    release.set()
    _drain(bridge)

    assert _payload(bench, request_id)["status"] == gitproto.STATUS_COMPLETED
    assert _payload(bench, discard)["discarded"] == 0
    assert len(_Stub.requests) == 3


def test_discard_ends_a_running_wait(bench, capsys, monkeypatch):
    """ A discard ends a wait at once. """
    monkeypatch.setattr(steps, "WAIT_SLICE", 0.01)
    assert bench.submit("--no-wait", "--wait", "3600", "--image",
                        bench.image("a.exe", b"a")) == cligitrun.EXIT_OK
    request_id = capsys.readouterr().out.strip()
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._poll()  # pylint: disable=protected-access
    gitclient.Client(bench.hand(), bench.remote,
                     "operator").submit_discard(running=True)
    bridge.tick()

    payload = _payload(bench, request_id)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert [result["status"] for result in payload["results"]
            ] == ["unreached: discarded", steps.STATUS_SKIPPED]
    assert not _Stub.requests


def test_discard_with_unreadable_commit_times(bench, capsys):
    """ An unreadable request is no older request of a discard. """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    bridge._fetch()
    bridge.queue = [request_id, "0" * 40]
    assert bridge._discard_older("1" * 40, {}) == 1
    assert bridge.queue == ["0" * 40]
    assert _payload(bench, request_id)["status"] == gitproto.STATUS_REJECTED


def test_malformed_discard_request_is_rejected(bench):
    """ The running flag of a discard request is a boolean. """
    hand = bench.hand()
    message = gitproto.encode_message(
        "spectest: bogus", "--- spectest-request ---", {
            "version": gitproto.VERSION,
            "kind": gitproto.KIND_DISCARD,
            "running": "yes",
        })
    commit = hand.commit_tree(hand.make_tree({}), message)
    bench.push(commit, gitproto.request_ref("tester", commit))
    bench.bridge()
    payload = _discarded(bench, commit)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert "'running' boolean" in payload["reason"]


def test_unreadable_request_counts_an_attempt(bench):
    """ A request commit which is not there counts a failed attempt. """
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    assert bridge._read("0" * 40) is None
    assert bridge.attempts == {"0" * 40: 1}


def test_unloadable_images_count_an_attempt(bench, capsys, monkeypatch):
    """ A Git error while the images load counts a failed attempt. """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(_arguments(bench))

    def _fail(_commit, _steps):
        raise gitwire.GitError("broken")

    monkeypatch.setattr(bridge, "_load_images", _fail)
    bridge.tick()
    assert bridge.attempts == {request_id: 1}
    assert not _Stub.requests


def test_unexpected_worker_error_is_raised(bench, capsys):
    """ An error which no rule covers ends the bridge. """
    _submit_to(bench, capsys, "t/a", "a.exe")
    _Stub.image_error = KeyError("bug")
    bridge = cligitbridge.Bridge(_arguments(bench))
    with pytest.raises(KeyError, match="bug"):
        bridge.tick()


def test_withdrawn_describe_request_is_skipped(bench):
    """ A describe target request withdrawn before its turn does not run. """
    client = gitclient.Client(bench.hand(), bench.remote, "tester")
    request_id = client.submit_describe_target("t/a")
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._fetch()  # pylint: disable=protected-access
    client.cleanup(request_id)
    bridge._dispatch()  # pylint: disable=protected-access
    assert not _Stub.requests
    assert not bench.refs()


def test_stop_waits_for_the_running_requests(bench, capsys):
    """ A stop of the loop answers the requests which still run. """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(_arguments(bench, once=False))
    run_image = _Stub.request_run_image

    def _stop(stub, request, timeout=None, metadata=()):
        bridge.stop = True
        time.sleep(0.2)
        return run_image(stub, request, timeout, metadata)

    _Stub.request_run_image = _stop
    try:
        bridge.run()
    finally:
        _Stub.request_run_image = run_image
    assert _payload(bench, request_id)["status"] == gitproto.STATUS_COMPLETED


def test_submitter_discards_the_queue(bench, capsys):
    """ The submitter command pushes a discard request and reports it. """
    _submit_to(bench, capsys, "t/a", "a.exe")
    assert bench.submit("--no-wait", "--discard-running") == EXIT_OK
    discard = capsys.readouterr().out.strip()
    bench.bridge()
    assert bench.submit("--collect", discard) == EXIT_OK
    assert "discarded 1 requests" in capsys.readouterr().err


def test_discard_takes_no_steps(bench):
    """ A discard with steps is a usage error. """
    assert bench.submit("--discard-queue",
                        images=[bench.image("a.exe",
                                            b"a")]) == cligitrun.EXIT_USAGE


def test_client_discards_the_queue(bench, capsys, monkeypatch):
    """ The client returns the number of discarded requests. """
    _submit_to(bench, capsys, "t/a", "a.exe")
    client = _client(bench, monkeypatch)
    assert client.discard() == 1


def test_discarded_must_be_an_integer(bench, monkeypatch):
    """ A discard response without a count is malformed. """
    hand = bench.hand()

    def _answer(_seconds):
        refs = bench.refs()
        request_id = next(iter(refs)).rpartition("/")[2]
        commit = hand.commit_tree(
            hand.make_tree({}),
            gitproto.encode_response(request_id, gitproto.STATUS_COMPLETED,
                                     []))
        bench.push(commit, gitproto.response_ref(request_id))

    monkeypatch.setattr(gitclient.time, "sleep", _answer)
    with gitclient.repository() as repo:
        with pytest.raises(gitproto.ProtocolError, match="discarded"):
            gitclient.Client(repo, bench.remote, "tester", 10.0, 0.0).discard()


def test_answer_of_a_worker_ends_the_wait(bench, capsys):
    """
    The answer of a running request is followed by the next poll at once, so
    a request which arrived during the run starts without the poll interval.
    """
    _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(
        _arguments(bench, once=False, poll_interval=3600.0))
    watchdog = threading.Timer(10.0, lambda: setattr(bridge, "stop", True))
    run_image = _Stub.request_run_image

    def _run(stub, request, timeout=None, metadata=()):
        if request.path.endswith("a.exe"):
            _submit_to(bench, capsys, "t/a", "b.exe")
        else:
            bridge.stop = True
        return run_image(stub, request, timeout, metadata)

    _Stub.request_run_image = _run
    watchdog.start()
    try:
        bridge.run()
    finally:
        watchdog.cancel()
        _Stub.request_run_image = run_image
    assert [os.path.basename(request.path)
            for request in _Stub.requests] == ["a.exe", "b.exe"]


def _allow_responses(bench):
    os.remove(os.path.join(bench.remote, "hooks", "pre-receive"))


def test_discard_survives_a_refused_response(bench, capsys):
    """
    A queued request whose discard cannot be answered never runs.  A later
    poll pushes the rejected response.
    """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    discard = gitclient.Client(bench.hand(), bench.remote,
                               "operator").submit_discard()
    bench.deny_responses()
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.tick()
    bridge.tick()
    assert request_id in bridge.discards
    assert not _Stub.requests

    _allow_responses(bench)
    bridge.tick()
    assert not bridge.discards
    assert not _Stub.requests
    payload = _payload(bench, request_id)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert discard in payload["reason"]

    # The count of the discard adds up over its attempts.
    assert _payload(bench, discard)["discarded"] == 1
    bridge.tick()
    assert not bridge.discard_counts


def test_discarded_run_keeps_its_results(bench, capsys, monkeypatch):
    """
    A stopped run whose rejection cannot be pushed keeps its results and
    does not run again.
    """
    entered, release = _gate(monkeypatch)
    request_id = _three_images(bench, capsys)
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._poll()  # pylint: disable=protected-access
    assert entered.wait(10.0)
    gitclient.Client(bench.hand(), bench.remote,
                     "operator").submit_discard(running=True)
    bridge._poll()  # pylint: disable=protected-access
    bench.deny_responses()
    release.set()
    _drain(bridge)
    assert request_id in bridge.discards

    _allow_responses(bench)
    bridge.tick()
    assert [
        result["status"] for result in _payload(bench, request_id)["results"]
    ] == ["success", "unreached: discarded", steps.STATUS_SKIPPED]
    assert len(_Stub.requests) == 1


def test_withdrawn_discard_is_forgotten(bench, capsys):
    """ A discarded request which the submitter withdraws is forgotten. """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    gitclient.Client(bench.hand(), bench.remote, "operator").submit_discard()
    bench.deny_responses()
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge.tick()
    assert request_id in bridge.discards
    gitclient.Client(bench.hand(), bench.remote, "tester").cleanup(request_id)
    bridge.tick()
    assert not bridge.discards


def test_discard_during_the_last_step_rejects(bench, capsys, monkeypatch):
    """ A run which a discard flagged is rejected even if it ran to its end. """
    entered, release = _gate(monkeypatch)
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(_arguments(bench))
    bridge._poll()  # pylint: disable=protected-access
    assert entered.wait(10.0)
    discard = gitclient.Client(bench.hand(), bench.remote,
                               "operator").submit_discard(running=True)
    bridge._poll()  # pylint: disable=protected-access
    release.set()
    _drain(bridge)

    payload = _payload(bench, request_id)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert [result["status"] for result in payload["results"]] == ["success"]
    assert _payload(bench, discard)["discarded"] == 1


def test_discard_before_the_first_step(bench, capsys):
    """ A job which a discard flagged before its first step runs nothing. """
    request_id = _three_images(bench, capsys)
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    bridge._fetch()
    payload = bridge._decode(request_id)
    job = cligitbridge._Job(request_id=request_id,
                            target=payload["target"],
                            exclusive=False,
                            request_steps=payload["steps"],
                            context=steps.Context(target=payload["target"],
                                                  timeout=1.0,
                                                  data={}),
                            reason="discarded early")
    job.discarded.set()
    bridge._work(job)
    bridge._finish(*bridge.done.get(timeout=1.0))
    assert not _Stub.requests
    payload = _payload(bench, request_id)
    assert payload["status"] == gitproto.STATUS_REJECTED
    assert [result["status"] for result in payload["results"]] == [
        "unreached: discarded", steps.STATUS_SKIPPED, steps.STATUS_SKIPPED
    ]


def test_dispatch_reads_each_request_once(bench, capsys, monkeypatch):
    """ The bridge reads the commit and its time once per request. """
    for name in ("a", "b", "c"):
        _submit_to(bench, capsys, "t/a", f"{name}.exe")
    bridge = cligitbridge.Bridge(_arguments(bench))
    calls = []
    for method in ("commit_message", "commit_time"):

        def _count(commit, method=method, real=getattr(bridge.repo, method)):
            calls.append((method, commit))
            return real(commit)

        monkeypatch.setattr(bridge.repo, method, _count)
    bridge.tick()
    assert len(_Stub.requests) == 3
    assert len(calls) == len(set(calls))
    assert len([call for call in calls if call[0] == "commit_message"]) == 3


def _run_until(bridge, done):
    """ Run the loop until done() is true, at most for ten seconds. """
    expired = threading.Event()

    def _expire():
        expired.set()
        bridge.stop = True

    watchdog = threading.Timer(10.0, _expire)
    watchdog.start()
    try:
        bridge.run()
    finally:
        watchdog.cancel()
    assert not expired.is_set()
    assert done()


def test_zero_poll_interval_collects_the_workers(bench, capsys):
    """
    Without a poll interval, an ended run is answered, so that the next run
    of its target starts.
    """
    first = _submit_to(bench, capsys, "t/a", "a.exe")
    second = _submit_to(bench, capsys, "t/a", "b.exe")
    bridge = cligitbridge.Bridge(
        _arguments(bench, once=False, poll_interval=0.0))
    run_image = _Stub.request_run_image

    def _run(stub, request, timeout=None, metadata=()):
        if _Stub.requests:
            bridge.stop = True
        return run_image(stub, request, timeout, metadata)

    _Stub.request_run_image = _run
    try:
        _run_until(
            bridge, lambda:
            {gitproto.response_ref(first),
             gitproto.response_ref(second)} <= set(bench.refs()))
    finally:
        _Stub.request_run_image = run_image


def test_stream_of_answers_collects_the_workers(bench, capsys, monkeypatch):
    """ A run ends with an answer while every poll answers something. """
    request_id = _submit_to(bench, capsys, "t/a", "a.exe")
    bridge = cligitbridge.Bridge(
        _arguments(bench, once=False, poll_interval=3600.0))
    ref = gitproto.response_ref(request_id)
    poll = cligitbridge.Bridge._poll  # pylint: disable=protected-access

    def _poll(self):
        poll(self)
        self.answered = True
        if ref in bench.refs():
            self.stop = True

    monkeypatch.setattr(cligitbridge.Bridge, "_poll", _poll)
    _run_until(bridge, lambda: ref in bench.refs())


def test_failed_withdrawal_check_keeps_the_order(bench, capsys, monkeypatch):
    """
    A request whose withdrawal check fails keeps its place, so that a younger
    request of its target does not start first.
    """
    recorder = _Recorder(monkeypatch, hold=0.0)
    _at(monkeypatch, -2)
    first = _submit_to(bench, capsys, "t/a", "a.exe")
    _at(monkeypatch, -1)
    _submit_to(bench, capsys, "t/a", "b.exe")
    bridge = cligitbridge.Bridge(_arguments(bench))
    # pylint: disable=protected-access
    bridge._fetch()
    remote_refs = bridge.repo.remote_refs
    failures = []

    def _fail_once(remote, *patterns):
        if not failures and first in patterns[0]:
            failures.append(patterns)
            raise gitwire.GitError("the remote hung up")
        return remote_refs(remote, *patterns)

    monkeypatch.setattr(bridge.repo, "remote_refs", _fail_once)
    bridge._guard(bridge._dispatch)
    assert failures
    assert bridge.queue[0] == first
    assert not bridge.running

    bridge._dispatch()
    _drain(bridge)
    assert recorder.index("end", "a.exe") < recorder.index("start", "b.exe")
