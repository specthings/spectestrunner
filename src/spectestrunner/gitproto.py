# SPDX-License-Identifier: BSD-2-Clause
""" Encode and decode the Git mediated test server protocol. """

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

import getpass
import re
import secrets
import socket
from typing import Any, Optional

import yaml

from spectestrunner import steps

#: The protocol version of the embedded YAML documents.
VERSION = 1

#: The request kind which runs a step sequence on a target.
KIND_RUN_STEPS = "run-steps"

#: The request kind which asks for the description of a target.
KIND_DESCRIBE_TARGET = "describe-target"

#: The request kind which reads the stored log records of the bridge and of
#: the test server.
KIND_READ_LOG = "read-log"

#: The request kind which discards the requests queued before it.
KIND_DISCARD = "discard"

#: The response status of a completed request.
STATUS_COMPLETED = "completed"

#: The response status of a permanently refused request.
STATUS_REJECTED = "rejected"

#: The reference name space of the protocol.
REF_PREFIX = "refs/spectest"

#: The reference name space of the requests.
REQUESTS_PREFIX = f"{REF_PREFIX}/requests"

#: The reference name space of the responses.
RESPONSES_PREFIX = f"{REF_PREFIX}/responses"

#: The reference pattern which matches everything of the protocol.
REF_PATTERN = f"{REF_PREFIX}/*"

#: The directory of the images within a request commit.
IMAGE_DIRECTORY = "images"

#: The directory of the outputs within a response commit.
OUTPUT_DIRECTORY = "output"

#: The directory of the log records within a response commit.
LOG_DIRECTORY = "log"

_REQUEST_BEGIN = "--- spectest-request ---"

_RESPONSE_BEGIN = "--- spectest-response ---"

_BLOCK_END = "--- end ---"

#: The number of random bytes of the nonce of a request.
_NONCE_BYTES = 16

_INVALID_REF_CHARACTERS = re.compile(r"[^A-Za-z0-9._-]")


class ProtocolError(ValueError):
    """ This error indicates a permanently malformed protocol message. """


def sanitize_ref_component(name: str) -> str:
    """ Return the name reduced to a valid reference name component. """
    value = _INVALID_REF_CHARACTERS.sub("-", name)
    value = re.sub(r"\.{2,}", ".", value)
    while value.endswith(".lock"):
        value = value[:-len(".lock")]
    value = value.strip("-.")
    if not value:
        raise ValueError(f"'{name}' has no valid reference name characters")
    return value


def get_default_submitter() -> str:
    """ Return the default submitter identifier of this host. """
    return sanitize_ref_component(
        f"{getpass.getuser()}-at-{socket.gethostname().split('.')[0]}")


def request_ref(submitter: str, request_id: str) -> str:
    """ Return the reference name of the request. """
    return f"{REQUESTS_PREFIX}/{submitter}/{request_id}"


def request_ref_pattern(request_id: str) -> str:
    """ Return a pattern matching the request reference of any submitter. """
    return f"{REQUESTS_PREFIX}/*/{request_id}"


def response_ref(request_id: str) -> str:
    """ Return the reference name of the response. """
    return f"{RESPONSES_PREFIX}/{request_id}"


def split_request_ref(ref: str) -> tuple[str, str]:
    """ Return the submitter and request identifier of the reference. """
    rest = ref[len(REQUESTS_PREFIX) + 1:]
    submitter, _, request_id = rest.rpartition("/")
    if not submitter or not request_id:
        raise ProtocolError(f"'{ref}' is not a request reference")
    return submitter, request_id


def split_response_ref(ref: str) -> str:
    """ Return the request identifier of the response reference. """
    request_id = ref[len(RESPONSES_PREFIX) + 1:]
    if not request_id or "/" in request_id:
        raise ProtocolError(f"'{ref}' is not a response reference")
    return request_id


def image_file(index: int, exe_path: str) -> str:
    """ Return the path of the image within the request commit. """
    name = sanitize_ref_component(exe_path.replace("/", "-"))
    return f"{IMAGE_DIRECTORY}/{index:04d}-{name}"


def output_file(index: int, exe_path: str) -> str:
    """ Return the path of the output within the response commit. """
    name = sanitize_ref_component(exe_path.replace("/", "-"))
    return f"{OUTPUT_DIRECTORY}/{index:04d}-{name}.out"


def log_file(source: str) -> str:
    """ Return the path of the log records of the source. """
    return f"{LOG_DIRECTORY}/{sanitize_ref_component(source)}.log"


def encode_message(subject: str, marker: str, payload: dict[str, Any]) -> str:
    """ Return a commit message with the payload embedded as YAML. """
    document = yaml.safe_dump(payload,
                              default_flow_style=False,
                              sort_keys=False)
    return f"{subject}\n\n{marker}\n{document}{_BLOCK_END}\n"


def decode_message(message: str, marker: str) -> dict[str, Any]:
    """ Return the YAML payload embedded in the commit message. """
    lines = message.splitlines()
    try:
        begin = lines.index(marker)
    except ValueError:
        # pylint: disable=raise-missing-from
        raise ProtocolError(f"the commit message has no '{marker}' block")
    try:
        end = lines.index(_BLOCK_END, begin + 1)
    except ValueError:
        # pylint: disable=raise-missing-from
        raise ProtocolError(f"the '{marker}' block is not terminated")
    try:
        payload = yaml.safe_load("\n".join(lines[begin + 1:end]))
    except yaml.YAMLError as err:
        raise ProtocolError(
            f"the '{marker}' block is no valid YAML: {err}") from err
    if not isinstance(payload, dict):
        raise ProtocolError(f"the '{marker}' block is no YAML mapping")
    version = payload.get("version")
    if version != VERSION:
        raise ProtocolError(f"unsupported protocol version '{version}'")
    return payload


def encode_request(submitter: str, target: str, timeout: float,
                   request_steps: list[dict[str, Any]]) -> str:
    """
    Return the commit message of a run steps request.  The submitter and a
    random nonce are part of the payload, so two submissions of an otherwise
    identical request get different request identifiers.
    """
    count = len(request_steps)
    plural = "" if count == 1 else "s"
    subject = f"spectest: request {count} step{plural} for {target}"
    return encode_message(
        subject, _REQUEST_BEGIN, {
            "version": VERSION,
            "kind": KIND_RUN_STEPS,
            "submitter": submitter,
            "nonce": secrets.token_hex(_NONCE_BYTES),
            "target": target,
            "timeout": timeout,
            "steps": request_steps,
        })


def encode_describe_target_request(submitter: str, target: str) -> str:
    """
    Return the commit message of a describe target request.  The nonce has
    the purpose of the one of a run steps request.
    """
    return encode_message(
        f"spectest: request the description of {target}", _REQUEST_BEGIN, {
            "version": VERSION,
            "kind": KIND_DESCRIBE_TARGET,
            "submitter": submitter,
            "nonce": secrets.token_hex(_NONCE_BYTES),
            "target": target,
        })


def encode_read_log_request(submitter: str, begin_time: float, end_time: float,
                            request_id: str, max_records: int) -> str:
    """
    Return the commit message of a read log request.  The nonce has the
    purpose of the one of a run steps request.
    """
    return encode_message(
        "spectest: request the log records", _REQUEST_BEGIN, {
            "version": VERSION,
            "kind": KIND_READ_LOG,
            "submitter": submitter,
            "nonce": secrets.token_hex(_NONCE_BYTES),
            "begin_time": begin_time,
            "end_time": end_time,
            "request_id": request_id,
            "max_records": max_records,
        })


def encode_discard_request(submitter: str, running: bool) -> str:
    """
    Return the commit message of a discard request.  If running is true, the
    request also stops the running requests.  The nonce has the purpose of
    the one of a run steps request.
    """
    scope = "the queued and running" if running else "the queued"
    return encode_message(
        f"spectest: request to discard {scope} requests", _REQUEST_BEGIN, {
            "version": VERSION,
            "kind": KIND_DISCARD,
            "submitter": submitter,
            "nonce": secrets.token_hex(_NONCE_BYTES),
            "running": running,
        })


def decode_request(message: str) -> dict[str, Any]:
    """ Return the request payload of the commit message. """
    payload = decode_message(message, _REQUEST_BEGIN)
    if not isinstance(payload.get("kind"), str):
        raise ProtocolError("the request has no 'kind'")
    return payload


def _check_image_step(step: dict[str, Any]) -> None:
    for key in ("path", "file", "digest"):
        if not isinstance(step.get(key), str):
            raise ProtocolError(f"an image step has no '{key}' string")
    breakpoints = step.get("breakpoints", [])
    if not isinstance(breakpoints, list) or not all(
            isinstance(item, int) for item in breakpoints):
        raise ProtocolError("an image step has no 'breakpoints' integer list")


def _check_action_step(step: dict[str, Any]) -> None:
    # The action string stays opaque here.  The test server owns the action
    # grammar and is the only place which parses it.
    for key in ("uid", "action"):
        if not isinstance(step.get(key), str) or not step[key]:
            raise ProtocolError(f"an action step has no '{key}' string")


def _check_wait_step(step: dict[str, Any]) -> None:
    try:
        steps.check_wait_seconds(step.get("seconds"))
    except ValueError as err:
        raise ProtocolError(f"a wait step has {err}") from err


def check_describe_target_request(payload: dict[str, Any]) -> None:
    """ Raise a protocol error if the describe target request is malformed. """
    if not isinstance(payload.get("target"), str):
        raise ProtocolError("the request has no 'target' string")


def check_read_log_request(payload: dict[str, Any]) -> None:
    """ Raise a protocol error if the read log request is malformed. """
    for key in ("begin_time", "end_time"):
        if isinstance(payload.get(key),
                      bool) or not isinstance(payload.get(key), (int, float)):
            raise ProtocolError(f"the request has no '{key}' number")
    if not isinstance(payload.get("request_id"), str):
        raise ProtocolError("the request has no 'request_id' string")
    max_records = payload.get("max_records")
    if isinstance(max_records,
                  bool) or not isinstance(max_records, int) or max_records < 0:
        raise ProtocolError(
            "the request has no non-negative 'max_records' integer")


def check_discard_request(payload: dict[str, Any]) -> None:
    """ Raise a protocol error if the discard request is malformed. """
    if not isinstance(payload.get("running", False), bool):
        raise ProtocolError("the request has no 'running' boolean")


def check_run_steps_request(payload: dict[str, Any]) -> None:
    """ Raise a protocol error if the run steps request is malformed. """
    if not isinstance(payload.get("target"), str):
        raise ProtocolError("the request has no 'target' string")
    if not isinstance(payload.get("timeout"), (int, float)):
        raise ProtocolError("the request has no 'timeout' number")
    request_steps = payload.get("steps")
    if not isinstance(request_steps, list) or not request_steps:
        raise ProtocolError("the request has no non-empty 'steps' list")
    for step in request_steps:
        if not isinstance(step, dict):
            raise ProtocolError("a step is no YAML mapping")
        kind = step.get("kind")
        if kind == steps.STEP_IMAGE:
            _check_image_step(step)
        elif kind == steps.STEP_ACTION:
            _check_action_step(step)
        elif kind == steps.STEP_WAIT:
            _check_wait_step(step)
        else:
            raise ProtocolError(f"a step has the unsupported kind '{kind}'")
        if not isinstance(step.get("continue_on_failure", False), bool):
            raise ProtocolError("a step has no 'continue_on_failure' boolean")


def encode_response(request_id: str,
                    status: str,
                    results: list[dict[str, Any]],
                    reason: Optional[str] = None,
                    details: Optional[dict[str, Any]] = None) -> str:
    """
    Return the commit message of a response.  The details are added to the
    payload and may replace the kind.
    """
    subject = f"spectest: {status} response for {request_id[:12]}"
    payload: dict[str, Any] = {
        "version": VERSION,
        "kind": KIND_RUN_STEPS,
        "request": request_id,
        "status": status,
    }
    if reason is not None:
        payload["reason"] = reason
    if details is not None:
        payload.update(details)
    payload["results"] = results
    return encode_message(subject, _RESPONSE_BEGIN, payload)


def decode_response(message: str) -> dict[str, Any]:
    """ Return the response payload of the commit message. """
    payload = decode_message(message, _RESPONSE_BEGIN)
    if payload.get("status") not in (STATUS_COMPLETED, STATUS_REJECTED):
        raise ProtocolError("the response has no valid 'status'")
    if not isinstance(payload.get("results"), list):
        raise ProtocolError("the response has no 'results' list")
    return payload
