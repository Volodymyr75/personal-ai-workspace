"""One-off Google Ads CSV analysis with local Ollama or hosted Groq."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from time import monotonic
from typing import cast
from uuid import uuid4

from paw.application.google_ads import MAX_BATCH_SOURCES
from paw.application.google_ads_interpretation import interpret_one_off, prepare_one_off_analysis
from paw.application.google_ads_report import render_one_off_report
from paw.domain.files import MAX_FILE_BYTES, InputError
from paw.domain.google_ads import GoogleAdsBatchSpec, GoogleAdsCsvSource, ReportType
from paw.domain.google_ads_interpretation import (
    BusinessContext,
    InterpretationProvider,
    InterpretationRequest,
    InterpretationResponse,
)
from paw.infrastructure.llm.groq import GROQ_MODEL, GroqProvider, validate_groq_evidence
from paw.infrastructure.llm.ollama import OllamaProvider

KINDS = {"campaign_summary", "campaign_daily", "search_keywords", "search_terms"}
GROQ_ERRORS = {
    "groq_campaign_source_required": "Supply one campaign_daily or campaign_summary CSV.",
    "groq_search_keywords_source_required": "Supply one search_keywords CSV.",
    "groq_search_terms_source_required": "Supply one search_terms CSV.",
    "groq_duplicate_source_profile": "Supply only one CSV per report role.",
    "groq_evidence_contains_possible_identifier": (
        "Remove the possible account name or identifier from the source labels or query text."
    ),
    "groq_api_key_required": "Set GROQ_API_KEY or supply --groq-key-file.",
    "invalid_groq_api_key": "Check the format of your Groq API key.",
    "groq_key_file_unreadable": "Check that your Groq key file is readable.",
    "groq_rate_limit_exceeded": "Groq quota or rate limit reached. Check Groq Console.",
    "groq_authentication_failed": "Groq rejected the API key. Check your key in Groq Console.",
    "groq_billing_required": "Groq requires billing for this request.",
    "groq_access_denied": "Groq denied access. Check this project's model permissions.",
    "groq_structured_output_failed": "Groq could not produce a response that matched the schema.",
    "groq_request_rejected": "Groq rejected the analysis request.",
    "groq_http_error": "Groq could not process the request.",
    "groq_timeout": "The request to Groq timed out.",
    "groq_unavailable": "Could not connect to Groq.",
}


def save(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")


class RecordingProvider:
    def __init__(self, provider: InterpretationProvider, output: Path):
        self.provider = provider
        self.output = output

    def interpret(self, request: InterpretationRequest) -> InterpretationResponse:
        save(
            self.output / "request.json",
            {
                "instructions": request.instructions,
                "evidence": json.loads(request.evidence_json),
                "output_schema": request.output_schema,
                "max_output_tokens": request.max_output_tokens,
                "call_id": request.call_id,
            },
        )
        started = monotonic()
        response = self.provider.interpret(request)
        duration = monotonic() - started
        with (self.output / "model-response.json").open("xb") as stream:
            stream.write(response.content)
        metadata = asdict(response)
        metadata.pop("content")
        metadata["call_id"] = request.call_id
        metadata["duration_seconds"] = duration
        save(self.output / "response-metadata.json", metadata)
        return response


def check_groq_sources(kinds: list[str]) -> None:
    campaign_count = sum(kind in {"campaign_summary", "campaign_daily"} for kind in kinds)
    if campaign_count == 0:
        raise InputError("groq_campaign_source_required")
    for kind in ("search_keywords", "search_terms"):
        if kind not in kinds:
            raise InputError(f"groq_{kind}_source_required")
    if campaign_count != 1 or len(kinds) != 3:
        raise InputError("groq_duplicate_source_profile")


def read_groq_key(path: Path | None) -> str:
    if path is None:
        return os.environ.get("GROQ_API_KEY", "").strip()
    try:
        with path.open(encoding="utf-8-sig") as stream:
            value = stream.read(513)
    except (OSError, UnicodeError):
        raise InputError("groq_key_file_unreadable") from None
    if len(value) > 512:
        raise InputError("invalid_groq_api_key")
    value = value.strip().removeprefix("GROQ_API_KEY=").strip()
    if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
        value = value[1:-1]
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-ref", required=True)
    parser.add_argument("--period-start", required=True, type=date.fromisoformat)
    parser.add_argument("--period-end", required=True, type=date.fromisoformat)
    parser.add_argument("--source", required=True, action="append", metavar="TYPE=CSV_PATH")
    parser.add_argument("--delimiter", choices=(",", ";"), default=",")
    parser.add_argument("--service", action="append", default=[])
    parser.add_argument("--geography")
    parser.add_argument("--provider", choices=("ollama", "groq"), default="ollama")
    parser.add_argument("--groq-key-file", type=Path)
    parser.add_argument("--model", choices=("ministral-3:3b", GROQ_MODEL))
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--max-output-tokens", type=int, default=1800)
    parser.add_argument("--timeout-seconds", type=float)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--prepare-only", action="store_true", help="Write the exact input without model invocation"
    )
    args = parser.parse_args()
    model = GROQ_MODEL if args.provider == "groq" else "ministral-3:3b"
    if args.model is not None and args.model != model:
        parser.error(f"--provider {args.provider} requires model {model}")
    output: Path | None = None
    try:
        if not 1 <= len(args.source) <= MAX_BATCH_SOURCES:
            raise InputError("invalid_source_count")
        source_paths = []
        for value in args.source:
            kind, sep, name = value.partition("=")
            if not sep or kind not in KINDS or not name:
                raise InputError("invalid_source_argument")
            source_paths.append((cast(ReportType, kind), Path(name)))
        if args.provider == "groq":
            check_groq_sources([kind for kind, _ in source_paths])
        sources = []
        for kind, path in source_paths:
            with path.open("rb") as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                raise InputError("file_too_large")
            sources.append(GoogleAdsCsvSource(path.name, kind, data, args.delimiter))
        spec = GoogleAdsBatchSpec(uuid4(), args.account_ref, args.period_start, args.period_end)
        prepared = prepare_one_off_analysis(
            spec, tuple(sources), BusinessContext(tuple(args.service), args.geography)
        )
        if args.provider == "groq":
            validate_groq_evidence(prepared["payload"], spec.account_ref)
        destination = args.output_dir or Path("artifacts") / "one-off" / str(spec.batch_id)
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        output = destination
        save(output / "prepared.json", prepared)
        if args.prepare_only:
            print(f"Prepared local evidence: {output}; no model call.")
            return 0
        timeout = args.timeout_seconds
        provider: InterpretationProvider
        if args.provider == "groq":
            provider = GroqProvider(
                api_key=read_groq_key(args.groq_key_file),
                timeout_seconds=60 if timeout is None else timeout,
            )
        else:
            provider = OllamaProvider(
                base_url=args.ollama_url,
                model=model,
                timeout_seconds=900 if timeout is None else timeout,
            )
        report = interpret_one_off(
            prepared, RecordingProvider(provider, output), max_output_tokens=args.max_output_tokens
        )
        save(output / "report.json", report)
        with (output / "report.md").open("x", encoding="utf-8") as stream:
            stream.write(render_one_off_report(report))
        print(f"Model report saved: {output / 'report.md'}")
        return 0
    except InputError as error:
        if output is not None and output.exists() and not (output / "failure.json").exists():
            save(output / "failure.json", {"status": "failed", "code": error.code})
        message = GROQ_ERRORS.get(error.code)
        print(f"Failed: {error.code}" + (f". {message}" if message else ""), file=sys.stderr)
        return 1
    except FileExistsError:
        print("Failed: output_exists", file=sys.stderr)
        return 1
    except OSError:
        print("Failed: local_file_error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
