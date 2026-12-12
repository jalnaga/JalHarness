"""워커 설정의 저장, 선택 및 실행 요청을 처리한다."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


TIERS = ("low", "medium", "high")
DEFAULT = {"mode": "default"}


def identifier(value):
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise ValueError("비어 있거나 제어 문자가 있는 모델 또는 effort입니다.")
    return value


def choice(value):
    if not isinstance(value, dict) or set(value) not in ({"model"}, {"model", "effort"}):
        raise ValueError("model과 선택적 effort가 필요합니다.")
    return {key: identifier(item) for key, item in value.items()}


def policy(value):
    if value == DEFAULT:
        return value
    if isinstance(value, dict) and value.get("mode") == "fixed":
        return {"mode": "fixed", **choice({k: v for k, v in value.items() if k != "mode"})}
    if isinstance(value, dict) and value.get("mode") == "complexity" and set(value) == {"mode", "tiers"}:
        tiers = value["tiers"]
        if isinstance(tiers, dict) and set(tiers) == set(TIERS):
            return {"mode": "complexity", "tiers": {k: choice(tiers[k]) for k in TIERS}}
    raise ValueError("default, fixed 또는 세 단계의 complexity 정책을 입력하세요.")


def checked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"연결 경로를 설정에 사용할 수 없습니다: {path}")
    return path


def read(path):
    try:
        return policy(json.loads(checked(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None


def save(path, value):
    checked(path.parent).mkdir(mode=0o700, parents=True, exist_ok=True)
    checked(path)
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary as stream:
            stream.write(json.dumps(policy(value), ensure_ascii=False).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def catalog(data):
    if not isinstance(data, dict):
        raise ValueError("호스트 기능은 JSON 객체여야 합니다.")
    result = {}
    for key in ("models", "efforts"):
        if key in data:
            entries = data[key]
            if key == "efforts" and isinstance(entries, dict):
                result[key] = {identifier(model): identifiers(options) for model, options in entries.items()}
            else:
                result[key] = identifiers(entries)
    return result


def identifiers(values):
    if not isinstance(values, list):
        raise ValueError("모델과 effort 목록은 배열이어야 합니다.")
    return [identifier(item) for item in values]


def resolve(value, available, complexity):
    requested = {}
    if value["mode"] == "complexity":
        if complexity not in TIERS:
            raise ValueError("--complexity low, medium 또는 high를 지정하세요.")
        requested = value["tiers"][complexity]
    elif value["mode"] == "fixed":
        requested = {k: v for k, v in value.items() if k != "mode"}
    for key, values in (("model", "models"), ("effort", "efforts")):
        supported = available.get(values)
        if isinstance(supported, dict):
            supported = supported.get(requested.get("model"))
        if key in requested and supported is not None and requested[key] not in supported:
            raise ValueError(f"{key} {requested[key]} 사용 불가. configure wizard로 재설정하거나 위임을 중단하세요.")
    return {"requested": requested, "confirmed": None}


def wizard(available):
    scope = yield ("저장 범위", ["personal", "project"])
    mode = yield ("정책", ["default", "fixed", "complexity", "reset"])
    value = {"mode": mode}
    if mode in ("fixed", "complexity"):
        tiers = {}
        for tier in TIERS if mode == "complexity" else ("fixed",):
            models = available.get("models")
            if models == []:
                raise ValueError("사용 가능한 모델이 없습니다. 환경 기본(default)을 선택하세요.")
            model = yield (f"{tier} 모델" + (" (목록 미제공, 직접 입력)" if models is None else ""), models)
            efforts = available.get("efforts")
            if isinstance(efforts, dict):
                efforts = efforts.get(model)
            selected = {"model": model}
            if efforts != []:
                use_effort = yield (f"{tier} effort 설정", ["default", "select"])
                if use_effort == "select":
                    selected["effort"] = yield (f"{tier} effort", efforts)
            tiers[tier] = choice(selected)
        if mode == "fixed":
            value.update(tiers["fixed"])
        else:
            value["tiers"] = tiers
    yield (f"{scope}에 적용 {json.dumps(value, ensure_ascii=False)}", ["apply"])
    return scope, value


def menu(available, answers):
    if answers is not None and not isinstance(answers, list):
        raise ValueError("answers는 선택 순서의 배열이어야 합니다.")
    steps = wizard(available)
    prompt, options = next(steps)
    index = 0
    while True:
        if answers is None:
            print(prompt, file=sys.stderr)
            for i, item in enumerate(options or [], 1):
                print(f"{i}. {item}", file=sys.stderr)
            print("0. 취소", file=sys.stderr)
            raw = sys.stdin.readline().strip()
            answer = raw
            if not raw or raw == "0":
                answer = None
            elif options is not None:
                if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= len(options):
                    continue
                answer = options[int(raw) - 1]
        elif index == len(answers):
            return {"prompt": prompt, "options": options, "cancel": None}
        else:
            answer = answers[index]
            index += 1
        if answer is None:
            return {"cancelled": True}
        identifier(answer)
        if options is not None and answer not in options:
            raise ValueError("현재 목록에서 다시 선택하세요.")
        try:
            prompt, options = steps.send(answer)
        except StopIteration as done:
            if answers is not None and index != len(answers):
                raise ValueError("추가 선택이 있습니다.")
            return done.value


def delegate(args, result):
    raw = args.host_argv or args.self_argv
    if not raw:
        raise ValueError("사용 가능한 위임 도구가 없습니다.")
    argv = json.loads(raw)
    if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv):
        raise ValueError("생성 명령은 비어 있지 않은 JSON 문자열 배열이어야 합니다.")
    for key, value in result["requested"].items():
        argv.extend(["--" + key, value])
    run = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, cwd=args.project)
    output = run.stdout.decode("utf-8", "backslashreplace").replace(os.linesep, "\n")
    if run.returncode:
        raise ValueError(f"워커 실행 실패 ({run.returncode}): {output}")
    try:
        receipt = json.loads(run.stdout)
        if not isinstance(receipt, dict):
            raise ValueError("영수증 객체가 필요합니다.")
        flags = [receipt[key] for key in ("ok", "success") if key in receipt]
        started = any(isinstance(receipt.get(key), str) and receipt[key].strip()
                      for key in ("id", "agent_id", "dispatchId"))
        accepted_status = receipt.get("status") in ("created", "started", "running", "succeeded", "success")
        if (any(flag is not True for flag in flags) or receipt.get("error")
                or ("status" in receipt and not accepted_status)
                or not (flags or started or accepted_status)):
            raise ValueError("생성이 거부되었거나 확인되지 않았습니다.")
        observed = receipt.get("actual")
        if observed is None and isinstance(receipt.get("result"), dict):
            launch = receipt["result"].get("launch")
            if isinstance(launch, dict):
                observed = launch.get("effective")
        if isinstance(observed, dict):
            result["confirmed"] = {
                key: identifier(observed[key]) for key in ("model", "effort")
                if observed.get(key) is not None
            } or None
    except ValueError as exc:
        raise ValueError(f"워커 영수증 확인 실패 ({exc}): {output}") from exc
    return {**result, "route": "host" if args.host_argv else "self", "receipt": receipt}


def run(args, common_dir):
    personal_root = Path(os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config")
    if not personal_root.is_absolute():
        raise ValueError("개인 설정 디렉터리에 절대 경로가 필요합니다.")
    paths = {"personal": checked(personal_root / "jal-harness") / "worker-policy.json",
             "project": common_dir / "jal-harness-worker-policy.json"}
    action, scope = args.action, args.scope
    if action in ("set", "reset") and scope is None:
        raise ValueError("--scope personal 또는 project를 지정하세요.")
    if action == "wizard":
        if args.json:
            data = json.load(sys.stdin)
            if isinstance(data, dict) and "answers" in data and not isinstance(data["answers"], list):
                raise ValueError("answers는 배열이어야 합니다.")
            step = menu(catalog(data), data.get("answers", []))
        else:
            data = json.loads(args.catalog_file.read_text(encoding="utf-8-sig")) if args.catalog_file else {}
            step = menu(catalog(data), None)
        if isinstance(step, dict):
            print(json.dumps(step, ensure_ascii=False))
            return 0
        scope, value = step
        action = "reset" if value["mode"] == "reset" else "set"
    elif action == "set":
        value = policy(json.load(sys.stdin))
    settings = {key: read(path) for key, path in paths.items()
                if action not in ("set", "reset") or key != scope}
    if action == "set":
        save(paths[scope], value)
        settings[scope] = value
    elif action == "reset":
        checked(paths[scope]).unlink(missing_ok=True)
        settings[scope] = None
    effective = settings["project"] or settings["personal"] or DEFAULT
    result = {**settings, "effective": effective}
    if action in ("resolve", "delegate"):
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError(f"configure {action}의 표준 입력에 호스트 기능 JSON 객체를 전달하세요. "
                             "호스트 목록이 없으면 PowerShell에서 '{}' | python project-workflow.py "
                             f'configure "<프로젝트 경로>" {action}을 실행하세요.')
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"호스트 기능 JSON의 {exc.lineno}줄 {exc.colno}열을 수정하세요. "
                             '예시 {"models":["모델"],"efforts":["medium"]}') from exc
        result = resolve(effective, catalog(data), args.complexity)
        if action == "delegate":
            result = delegate(args, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
