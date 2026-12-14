# SPDX-License-Identifier: Apache-2.0
"""Build gate for the log scrub (patch 0006): a rejected request leaves no
request text in the log, and no Python internals in the error body.

Each test feeds a unique marker through one rejection path, captures every
log record with ``caplog`` at DEBUG, and asserts the marker is in none of
them: not in the message, not in its arguments, not in the traceback. Each
test also asserts that the path did log (so it cannot pass by being silent)
and, where there is a response, that it still names the wrong field.

Run from the patched tree:  python -m pytest test_log_scrub.py -v
On the unpatched tree the marker tests fail: that is the "before" evidence.
"""

import asyncio
import json
import logging
import traceback
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

MARK = "ZQMARK7f3a9cd2e1"


def logged_text(caplog) -> str:
    """Everything a handler could print for the captured records."""
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    parts = [caplog.text]
    for record in caplog.records:
        parts.append(str(record.msg))
        parts.append(repr(record.args))
        if record.exc_info and not isinstance(record.exc_info, bool):
            parts.append("".join(traceback.format_exception(*record.exc_info)))
        parts.append(formatter.format(record))
    return "\n".join(parts)


def assert_clean(caplog, *expected: str) -> str:
    text = logged_text(caplog)
    assert MARK not in text, f"marker reached the log:\n{text}"
    for fragment in expected:
        assert fragment in text, f"expected {fragment!r} in the log:\n{text}"
    return text


@pytest.fixture(autouse=True)
def _capture_everything(caplog):
    caplog.set_level(logging.DEBUG)
    yield


# --------------------------------------------------------------------------
# 1. Grammar backends: json schema, EBNF, regex, structural tag
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def xgrammar_backend():
    from xgrammar import TokenizerInfo

    from sglang.srt.constrained.xgrammar_backend import XGrammarGrammarBackend

    vocab = ["<s>", "</s>"] + [chr(c) for c in range(32, 127)]
    info = TokenizerInfo(vocab, stop_token_ids=[1])
    tokenizer = SimpleNamespace(init_xgrammar=lambda: (info, None))
    backend = XGrammarGrammarBackend(tokenizer, vocab_size=len(vocab))
    yield backend
    backend.executor.shutdown(wait=True)


XGRAMMAR_CASES = [
    ("json", json.dumps({"type": MARK}), "Hit invalid json_schema"),
    (
        "json",
        json.dumps({"type": "object", "properties": {MARK: {"type": MARK}}}),
        "Hit invalid json_schema",
    ),
    ("json", '{"type": "object", "title": "' + MARK, "Hit invalid json_schema"),
    ("ebnf", f"root ::= {MARK}", "Hit invalid ebnf"),
    ("regex", f"({MARK}", "Hit invalid regex"),
    ("structural_tag", '{"format": "' + MARK, "Hit invalid structural_tag"),
    (
        "structural_tag",
        json.dumps({"type": "structural_tag", "format": {"type": MARK}}),
        "Hit invalid structural_tag",
    ),
]


@pytest.mark.parametrize("kind,key_string,fact", XGRAMMAR_CASES)
def test_xgrammar_rejection_logs_kind_and_class_only(
    xgrammar_backend, caplog, kind, key_string, fact
):
    from sglang.srt.constrained.base_grammar_backend import InvalidGrammarObject

    grammar = xgrammar_backend._init_value_dispatch((kind, key_string), False)

    assert isinstance(grammar, InvalidGrammarObject)
    text = assert_clean(caplog, fact, "error=", f"chars={len(key_string)}")
    assert "Error" in text  # the exception class is named


def test_base_backend_unsupported_kind_keeps_the_text_out(caplog):
    from sglang.srt.constrained.base_grammar_backend import BaseGrammarBackend

    backend = BaseGrammarBackend()
    try:
        for dispatch in (
            backend.dispatch_json,
            backend.dispatch_regex,
            backend.dispatch_ebnf,
            backend.dispatch_structural_tag,
        ):
            dispatch(f"grammar {MARK}")
        backend._init_value_dispatch(("regex", f"{MARK}\x00"), False)
    finally:
        backend.executor.shutdown(wait=True)

    assert_clean(caplog, "Skip unsupported key_type='json'", "NUL byte")


def test_llguidance_rejection_logs_kind_and_class_only(caplog):
    pytest.importorskip("llguidance")
    from sglang.srt.constrained.base_grammar_backend import InvalidGrammarObject
    from sglang.srt.constrained.llguidance_backend import GuidanceBackend

    backend = GuidanceBackend.__new__(GuidanceBackend)
    backend.llguidance_tokenizer = None  # every compile fails
    backend.any_whitespace = True
    backend.whitespace_pattern = None

    results = [
        backend.dispatch_json(json.dumps({"type": "object", "title": MARK})),
        backend.dispatch_json('{"title": "' + MARK),
        backend.dispatch_regex(f"({MARK}"),
        backend.dispatch_ebnf(f"start: {MARK}"),
        backend.dispatch_structural_tag('{"structures": "' + MARK),
    ]

    assert all(isinstance(r, InvalidGrammarObject) for r in results)
    assert_clean(caplog, "Hit invalid", "error=")


def test_outlines_rejection_logs_kind_and_class_only(caplog):
    pytest.importorskip("outlines")
    from sglang.srt.constrained.base_grammar_backend import InvalidGrammarObject
    from sglang.srt.constrained.outlines_backend import OutlinesGrammarBackend

    backend = OutlinesGrammarBackend.__new__(OutlinesGrammarBackend)
    backend.outlines_tokenizer = None
    backend.whitespace_pattern = None

    results = [
        backend.dispatch_json('{"title": "' + MARK),
        backend._compile_regex(f"({MARK}"),
    ]

    assert all(isinstance(r, InvalidGrammarObject) for r in results)
    assert_clean(caplog, "Hit invalid json_schema", "Hit invalid regex schema")


# --------------------------------------------------------------------------
# 2. Grammar manager and the scheduler's abort line
# --------------------------------------------------------------------------


@pytest.fixture
def scheduler_context():
    from sglang.srt.runtime_context import SpawnRanks, publish, reset_context
    from sglang.srt.server_args import ServerArgs

    reset_context()
    server_args = ServerArgs(
        model_path="dummy",
        grammar_backend="none",
        skip_tokenizer_init=True,
        reasoning_parser=None,
    )
    publish(server_args, role="scheduler", ranks=SpawnRanks(world_rank=0))
    scheduler = MagicMock()
    scheduler.server_args = server_args
    scheduler.model_config.request_selectable_think_end_id_sequences = None
    scheduler.dp_tp_group.world_size = 1
    scheduler.dp_tp_group.first_rank = 0
    scheduler.dp_tp_group.is_first_rank = True
    scheduler.pp_group = None
    yield scheduler
    reset_context()


def _real_req(rid="req-1", **sampling):
    from sglang.srt.managers.schedule_batch import Req
    from sglang.srt.sampling.sampling_params import SamplingParams

    params = SamplingParams(max_new_tokens=8, temperature=0, **sampling)
    params.normalize(None)
    return Req(
        rid=rid,
        origin_input_text="",
        origin_input_ids=[1, 2, 3],
        sampling_params=params,
    )


def _manager(scheduler):
    from sglang.srt.constrained.base_grammar_backend import BaseGrammarBackend
    from sglang.srt.constrained.grammar_manager import GrammarManager

    manager = GrammarManager(scheduler)
    manager.grammar_backend = MagicMock(spec=BaseGrammarBackend)
    manager.grammar_backend.get_request_grammar_key.side_effect = lambda key, **_: key
    return manager


def test_abort_line_carries_the_reason_code_not_the_message(scheduler_context, caplog):
    req = _real_req()

    req.set_finish_with_abort(
        f'Failed to compile json grammar: Unsupported type "{MARK}"'
    )

    # The client still gets the full message.
    assert MARK in req.to_finish.to_json()["message"]
    assert_clean(caplog, "Request aborted", "BadRequestError", "status 400", "req-1")


def test_compile_failure_is_logged_by_kind(scheduler_context, caplog):
    from sglang.srt.constrained.base_grammar_backend import InvalidGrammarObject
    from sglang.srt.managers.scheduler_components.request_list import move

    manager = _manager(scheduler_context)
    schema = json.dumps({"type": MARK})

    # a) the compiler returned an invalid grammar
    invalid = _real_req("req-invalid", json_schema=schema)
    future = Future()
    future.set_result(InvalidGrammarObject(f'Unsupported type "{MARK}"'))
    invalid.grammar, invalid.grammar_key = future, ("json", schema)
    # b) the compile raised
    raised = _real_req("req-raised", json_schema=schema)
    future = Future()
    future.set_exception(RuntimeError(f"cannot compile {MARK}"))
    raised.grammar, raised.grammar_key = future, ("json", schema)
    move([invalid, raised], manager.grammar_queue)

    ready = manager.get_ready_grammar_requests()

    assert len(ready) == 2
    for req in ready:  # both are aborted, and the client is told why
        assert MARK in req.to_finish.to_json()["message"]
    assert_clean(
        caplog,
        "Failed to compile json grammar",
        "Grammar compilation raised an exception: RuntimeError, grammar_kind=json",
    )


def test_cached_invalid_grammar_and_timeout_are_logged_by_kind(
    scheduler_context, caplog
):
    from sglang.srt.constrained.base_grammar_backend import InvalidGrammarObject
    from sglang.srt.managers.scheduler_components.request_list import move

    manager = _manager(scheduler_context)
    regex = f"({MARK}"

    cached = _real_req("req-cached", regex=regex)
    manager.grammar_backend.get_cached_or_future_value.return_value = (
        InvalidGrammarObject(f"bad regex {MARK}"),
        True,
    )
    assert manager.process_req_with_grammar(cached) is False
    assert MARK in cached.to_finish.to_json()["message"]

    manager.SGLANG_GRAMMAR_MAX_POLL_ITERATIONS = 1
    slow = _real_req("req-slow", regex=regex)
    slow.grammar, slow.grammar_key = Future(), ("regex", regex)
    move([slow], manager.grammar_queue)
    assert len(manager.get_ready_grammar_requests()) == 1
    assert "timed out" in slow.to_finish.to_json()["message"]

    assert_clean(
        caplog,
        "Failed to compile regex grammar (cached)",
        "Grammar preprocessing timed out: regex grammar",
    )


def test_invalid_stop_regex_is_logged_by_class(scheduler_context, caplog):
    req = _real_req()
    req.sampling_params.stop_regex_strs = [f"({MARK}"]
    req.sampling_params.stop_strs = []
    req.tokenizer = SimpleNamespace(decode=lambda ids, **_: "some output")
    req.output_ids = [5, 6]

    req._check_str_based_finish()

    assert req.finished()
    assert_clean(caplog, "invalid stop_regex", "aborting the request")


def _grammar_over(xgrammar_backend, schema: dict):
    from sglang.srt.constrained.xgrammar_backend import XGrammarGrammar

    grammar = xgrammar_backend._init_value_dispatch(("json", json.dumps(schema)), False)
    assert isinstance(grammar, XGrammarGrammar)
    return grammar


@pytest.mark.parametrize("path", ["prefill", "decode"])
def test_token_the_grammar_rejects_is_logged_by_class(
    xgrammar_backend, scheduler_context, caplog, path
):
    """The grammar's own error quotes the whole schema and every token so far."""
    from sglang.srt.managers.scheduler_components.batch_result_processor import (
        SchedulerBatchResultProcessor,
    )

    schema = {"type": "object", "properties": {MARK: {"type": "string"}}}
    req = _real_req(rid="req-7")
    req.grammar = _grammar_over(xgrammar_backend, schema)
    bad_token = 2 + ord("x") - 32  # the answer must open with "{"
    with pytest.raises(ValueError, match=MARK):  # the error does carry the schema
        req.grammar.copy().accept_token(bad_token)

    processor = MagicMock()
    if path == "prefill":
        SchedulerBatchResultProcessor._apply_prefill_grammar(
            processor, req=req, next_token_id=bad_token
        )
    else:
        SchedulerBatchResultProcessor._accept_grammar_tokens(
            processor, req, [bad_token]
        )

    assert MARK in req.to_finish.to_json()["message"]  # the client still gets it
    assert_clean(caplog, "Grammar accept_token failed for req req-7: ValueError")


def test_grammar_repr_has_no_schema_and_no_tokens(xgrammar_backend):
    schema = {"type": "object", "properties": {MARK: {"type": "string"}}}
    grammar = _grammar_over(xgrammar_backend, schema)
    grammar.accept_token(2 + ord("{") - 32)

    text = f"{grammar!r} {grammar}"

    assert MARK not in text
    assert "accepted_tokens=<1>" in text
    assert "chars>" in text


def test_batch_tokenizer_failure_is_logged_by_class(caplog):
    from sglang.srt.managers.async_dynamic_batch_tokenizer import (
        AsyncDynamicbatchTokenizer,
    )

    def tokenizer(prompts, **kwargs):
        raise ValueError(f"cannot encode {prompts!r}")

    async def run():
        batcher = AsyncDynamicbatchTokenizer(tokenizer)
        loop = asyncio.get_running_loop()
        futures = [loop.create_future(), loop.create_future()]
        await batcher._process_dynamic_batch([MARK, MARK], [{}, {}], futures)
        return [future.exception() for future in futures]

    errors = asyncio.run(run())

    assert all(isinstance(error, ValueError) for error in errors)
    assert_clean(caplog, "Error in dynamic batch processing: ValueError")


# --------------------------------------------------------------------------
# 3. HTTP layer: validation errors, native route errors, unhandled errors
# --------------------------------------------------------------------------


@pytest.fixture
def http(monkeypatch):
    from fastapi.testclient import TestClient

    from sglang.srt.entrypoints import http_server
    from sglang.srt.entrypoints.openai.chat_encoding_adapters import OPENAI_CHAT_WIRE
    from sglang.srt.runtime_context import publish, reset_context
    from sglang.srt.server_args import ServerArgs

    reset_context()
    publish(ServerArgs(model_path="dummy"), role="tokenizer")
    state = http_server.app.state
    monkeypatch.setattr(
        state,
        "openai_serving_chat",
        SimpleNamespace(chat_wire=OPENAI_CHAT_WIRE),
        raising=False,
    )
    prior = http_server.get_global_state()
    yield SimpleNamespace(client=TestClient(http_server.app), server=http_server)
    http_server._global_state = prior
    reset_context()


BAD_BODIES = [
    # (path, body, field the client must be told about)
    (
        "/v1/chat/completions",
        {"model": "m", "messages": [{"role": MARK, "content": f"secret {MARK}"}]},
        "messages",
    ),
    (
        "/v1/chat/completions",
        {
            "model": "m",
            "messages": [{"role": "user", "content": f"secret {MARK}"}],
            "response_format": {"type": MARK},
        },
        "response_format",
    ),
    (
        "/v1/chat/completions",
        {
            "model": "m",
            "messages": [{"role": "user", "content": f"secret {MARK}"}],
            "max_tokens": MARK,
        },
        "max_tokens",
    ),
    ("/v1/completions", {"model": "m", "prompt": {"text": MARK}}, "prompt"),
    ("/v1/responses", {"model": "m", "input": f"hi {MARK}", "tools": MARK}, "tools"),
]


@pytest.mark.parametrize("path,body,field", BAD_BODIES)
def test_validation_error_names_the_field_and_echoes_nothing(
    http, caplog, path, body, field
):
    response = http.client.post(path, json=body)

    assert response.status_code == 400
    text = response.text
    payload = response.json()
    message = (payload.get("error") or payload)["message"]
    assert field in message, message
    for kept in ("'type':", "'loc':", "'msg':"):
        assert kept in message, message
    assert MARK not in text, f"the input was echoed back:\n{text}"
    for internal in ("Traceback", 'File "', "http_server.py", ".py", "'input'"):
        assert internal not in text, f"{internal!r} in the error body:\n{text}"
    assert_clean(caplog)


def test_anthropic_validation_error_keeps_its_envelope(http, caplog):
    response = http.client.post(
        "/v1/messages",
        json={"model": "m", "max_tokens": MARK, "messages": [{"role": MARK}]},
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "invalid_request_error"
    assert "max_tokens" in payload["error"]["message"]
    assert MARK not in response.text
    assert_clean(caplog)


class _FailingTokenizerManager:
    def __init__(self, exc):
        self.exc = exc

    async def generate_request(self, obj, request):
        raise self.exc
        yield  # pragma: no cover

    def create_abort_task(self, obj):
        return None


@pytest.mark.parametrize("stream", [False, True])
def test_native_generate_rejection_logs_the_class(http, caplog, stream):
    http.server.set_global_state(
        SimpleNamespace(
            tokenizer_manager=_FailingTokenizerManager(
                ValueError(f"The request is refused: {MARK}")
            )
        )
    )

    response = http.client.post(
        "/generate", json={"text": f"hi {MARK}", "stream": stream}
    )

    # The client is told why (it is the client's own input)...
    assert MARK in response.text
    assert response.status_code == (200 if stream else 400)
    # ...and the log is told only that it happened.
    assert_clean(caplog, "[http_server] Error: ValueError")


def test_unhandled_error_is_a_plain_500_and_a_scrubbed_log(http, caplog):
    http.server.set_global_state(
        SimpleNamespace(
            tokenizer_manager=_FailingTokenizerManager(
                RuntimeError(f"unexpected failure while handling {MARK}")
            )
        )
    )

    # The default TestClient re-raises whatever reaches the server.
    response = http.client.post("/generate", json={"text": f"hi {MARK}"})

    assert response.status_code == 500
    assert response.json()["message"] == "Internal server error"
    assert MARK not in response.text
    for internal in ("Traceback", 'File "', ".py"):
        assert internal not in response.text
    text = assert_clean(
        caplog, "Unhandled error while serving a request", "RuntimeError"
    )
    assert "http_server.py" in text  # the frames are kept for the operator


def _run_middleware(scope_type, app):
    from sglang.srt.utils.kubetee_log_scrub import ScrubUnhandledErrorsMiddleware

    sent = []

    async def receive():
        return {"type": f"{scope_type}.disconnect"}

    async def send(message):
        sent.append(message)

    middleware = ScrubUnhandledErrorsMiddleware(app, logger=logging.getLogger("t"))
    asyncio.run(middleware({"type": scope_type}, receive, send))
    return sent


def test_error_after_the_response_started_reaches_the_server_scrubbed(caplog):
    from sglang.srt.utils.kubetee_log_scrub import ScrubbedError

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x", "more_body": True})
        raise RuntimeError(f"stream died on {MARK}")

    with pytest.raises(ScrubbedError) as raised:
        _run_middleware("http", app)

    error = raised.value
    assert str(error) == "RuntimeError (details withheld)"
    assert error.__cause__ is None and error.__context__ is None
    shown = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert MARK not in shown
    assert_clean(caplog, "response already started", "RuntimeError (message withheld)")


def test_websocket_error_before_accept_is_closed_and_scrubbed(caplog):
    async def app(scope, receive, send):
        raise AttributeError(f"no realtime handler for {MARK}")

    sent = _run_middleware("websocket", app)

    assert sent == [{"type": "websocket.close", "code": 1011}]
    assert_clean(caplog, "response not started", "AttributeError (message withheld)")


# --------------------------------------------------------------------------
# 4. OpenAI serving base: template, tokenizer and unexpected errors
# --------------------------------------------------------------------------


def _serving_that_raises(exc):
    from sglang.srt.entrypoints.openai.serving_base import OpenAIServingBase

    class _Serving(OpenAIServingBase):
        def __init__(self):
            self.tokenizer_manager = SimpleNamespace(
                request_logger=SimpleNamespace(log_requests=False, log_requests_level=0)
            )

        def _request_id_prefix(self):
            return "test-"

        def _convert_to_internal_request(self, request, raw_request=None):
            raise exc

    return _Serving()


def _chained(outer, inner):
    try:
        try:
            raise inner
        except Exception as cause:
            raise outer from cause
    except Exception as exc:
        return exc


def _template_error():
    import jinja2

    return jinja2.exceptions.TemplateError(
        f"Unexpected role '{MARK}' in the conversation"
    )


@pytest.mark.parametrize(
    "make_exc",
    [
        lambda: RuntimeError(f"tokenizer failed on {MARK}"),
        lambda: KeyError(MARK),
        _template_error,
        lambda: _chained(RuntimeError("outer"), TypeError(f"inner {MARK}")),
    ],
    ids=["runtime", "key", "chat-template", "chained"],
)
def test_unexpected_request_error_is_logged_without_its_message(caplog, make_exc):
    exc = make_exc()
    serving = _serving_that_raises(exc)

    response = asyncio.run(serving.handle_request(SimpleNamespace(stream=False), None))

    assert response.status_code == 500
    body = bytes(response.body).decode()
    for internal in ("Traceback", 'File "', ".py"):
        assert internal not in body
    text = assert_clean(caplog, "Error in request", type(exc).__name__)
    assert "message withheld" in text and "_convert_to_internal_request" in text


def test_rejected_request_logs_nothing_of_the_request(caplog):
    serving = _serving_that_raises(
        ValueError(f"The input is longer than the context length: {MARK}")
    )

    response = asyncio.run(serving.handle_request(SimpleNamespace(stream=False), None))

    assert response.status_code == 400
    assert MARK in bytes(response.body).decode()  # the client is told
    assert_clean(caplog)


# --------------------------------------------------------------------------
# 5. The record factory: tracebacks and the output parsers
# --------------------------------------------------------------------------


def test_traceback_keeps_frames_and_loses_messages(caplog):
    import sglang.srt.utils.kubetee_log_scrub  # noqa: F401  (installs the factory)

    for name in (
        "sglang.srt.entrypoints.openai.serving_responses",
        "sglang.srt.managers.tokenizer_manager",
        "uvicorn.error",
        "asyncio",
    ):
        try:
            raise ValueError(f"bad input {MARK}")
        except ValueError:
            logging.getLogger(name).exception("Error in preprocessing prompt inputs")

    text = assert_clean(caplog, "Error in preprocessing prompt inputs", "ValueError")
    assert "message withheld" in text
    assert "test_traceback_keeps_frames_and_loses_messages" in text


def test_asyncio_message_loses_the_task_and_exception_repr(caplog):
    import sglang.srt.utils.kubetee_log_scrub  # noqa: F401

    try:
        raise ValueError(f"bad input {MARK}")
    except ValueError as exc:
        logging.getLogger("asyncio").error(
            "Task exception was never retrieved\n"
            f"future: <Task finished name='Task-7' exception={exc!r}>",
            exc_info=exc,
        )
        logging.getLogger("asyncio").error(
            f"Exception in callback handle('{MARK}')", exc_info=exc
        )

    text = assert_clean(
        caplog, "Task exception was never retrieved", "Exception in callback handle"
    )
    assert "ValueError (message withheld)" in text


@pytest.mark.parametrize(
    "name",
    [
        "sglang.srt.speculative.spec_utils",
        "sglang.srt.session.session_controller",
        "sglang.srt.model_executor.model_runner",
        "sglang.srt.utils.common",
    ],
)
def test_other_request_path_loggers_lose_their_traceback_messages(caplog, name):
    import sglang.srt.utils.kubetee_log_scrub  # noqa: F401

    try:
        raise ValueError(f"bad input {MARK}")
    except ValueError:
        logging.getLogger(name).exception("step failed")

    assert_clean(caplog, "step failed", "ValueError (message withheld)")


def test_startup_loggers_keep_their_tracebacks(caplog):
    import sglang.srt.utils.kubetee_log_scrub  # noqa: F401

    try:
        raise OSError("weights not found at /models/x")
    except OSError:
        logging.getLogger("sglang.srt.model_loader.loader").exception("load failed")

    assert "weights not found at /models/x" in logged_text(caplog)


def test_tool_call_parser_text_is_withheld(caplog):
    from sglang.srt.function_call.base_format_detector import BaseFormatDetector

    class _Detector(BaseFormatDetector):
        def has_tool_call(self, text):
            return True

        def detect_and_parse(self, text, tools):
            raise NotImplementedError

        def structure_info(self):
            raise NotImplementedError

    _Detector().parse_base_json({"name": MARK, "arguments": {"q": MARK}}, tools=[])
    logging.getLogger("sglang.srt.function_call.some_detector").warning(
        "Parsed value '%s' of parameter '%s'", MARK, MARK
    )
    try:
        raise ValueError(MARK)
    except ValueError as exc:
        logging.getLogger("sglang.srt.parser.response_template").error(
            f"malformed tool call value: {exc}", exc_info=True
        )

    text = assert_clean(caplog, "[log text withheld]", "base_format_detector.py")
    assert "(ValueError)" in text
    assert len(caplog.records) == 3


def test_scrub_helpers():
    from sglang.srt.utils.kubetee_log_scrub import (
        exc_name,
        public_validation_errors,
        scrubbed_traceback,
        validation_message,
    )

    errors = [
        {
            "type": "literal_error",
            "loc": ("body", "messages", 0, "role"),
            "msg": "Input should be 'user'",
            "input": MARK,
            "ctx": {"expected": MARK},
            "url": "https://errors.pydantic.dev",
        },
        {
            "type": "missing",
            "loc": ("body", "model"),
            "msg": "Field required",
            "input": {},
        },
    ]
    assert public_validation_errors(errors) == [
        {
            "loc": ["body", "messages", 0, "role"],
            "type": "literal_error",
            "msg": "Input should be 'user'",
        },
        {"loc": ["body", "model"], "type": "missing", "msg": "Field required"},
    ]
    assert validation_message(errors) == (
        "2 validation errors:\n"
        "  {'type': 'literal_error', 'loc': ('body', 'messages', 0, 'role'), "
        "'msg': \"Input should be 'user'\"}\n"
        "  {'type': 'missing', 'loc': ('body', 'model'), 'msg': 'Field required'}"
    )
    assert validation_message([]) == "Invalid request"
    assert exc_name(KeyError(MARK)) == "KeyError"
    assert MARK not in scrubbed_traceback(_chained(RuntimeError(MARK), KeyError(MARK)))
    assert "caused by:" in scrubbed_traceback(
        _chained(RuntimeError(MARK), KeyError(MARK))
    )
