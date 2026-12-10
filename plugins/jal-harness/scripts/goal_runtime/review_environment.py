"""리뷰 프로세스의 환경을 격리하고 Windows 접근 실패를 진단한다."""
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from . import changes, host
from .plan import GoalError, array, fields, verification_argv


GROUP = "CodexSandboxUsers"
PROBE_ERROR = "jal-review-probe-error:"
PROBE_RESULT = "jal-review-probe-result:"
PROBE = '''import importlib.util, json, os, pathlib, site, sys, tempfile

def report_error(operation, path, error):
    if isinstance(error, PermissionError) or getattr(error, 'winerror', None) == 5:
        print('jal-review-probe-error:' + json.dumps({'operation': operation, 'path': str(path)}), file=sys.stderr)

paths = [pathlib.Path(name) for name in (sys.executable, sys._base_executable,
         getattr(os, '__file__', None), *sys.argv[2:]) if name]
config = pathlib.Path(sys.prefix) / 'pyvenv.cfg'
if config.is_file():
    paths.append(config)
if os.name == 'nt':
    active_sites = set([*site.getsitepackages(), site.getusersitepackages()]).intersection(sys.path)
    for folder in sorted({pathlib.Path(name) for name in (*active_sites, *json.loads(sys.argv[1]))}):
        try:
            paths.extend(sorted(entry for entry in folder.iterdir() if entry.suffix.lower() == '.pth'))
        except FileNotFoundError:
            continue
        except OSError as error:
            report_error('read', folder, error)
            raise
spec = importlib.util.find_spec('pytest')
if spec and spec.origin:
    paths.append(pathlib.Path(spec.origin))
for path in dict.fromkeys(paths):
    try:
        with path.open('rb') as stream:
            stream.read(1)
    except OSError as error:
        report_error('read', path, error)
        raise
documents = pathlib.Path(os.environ['USERPROFILE'] if os.name == 'nt' else os.environ['HOME']) / 'Documents'
for path in dict.fromkeys([*(pathlib.Path(os.environ[key]) for key in ('TEMP', 'TMP', 'HOME', 'USERPROFILE')), documents]):
    try:
        with tempfile.TemporaryFile(dir=path, prefix='jal-review-probe-') as stream:
            stream.write(b'probe')
    except OSError as error:
        report_error('write', path, error)
        raise
print('jal-review-probe-result:' + json.dumps({'paths': [str(path) for path in dict.fromkeys(paths)],
                                             'base_executable': sys._base_executable}))
'''

RESUME_WRITE = "거부된 쓰기를 지정된 임시 경로로 옮긴 뒤 같은 goal ID와 원문으로 리뷰를 재개하세요."
WINDOWS_CHILD_ENV = ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                     "HOMEDRIVE", "HOMEPATH", "XDG_CACHE_HOME", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING")
WINDOWS_SCRATCH_CLEANUP = '''import os, shutil, sys

with os.scandir(sys.argv[1]) as entries:
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
'''


class ReviewError(GoalError):
    def __init__(self, reason, **detail):
        self.reason, self.detail = reason, detail
        super().__init__(reason + ":" + json.dumps(detail, ensure_ascii=False))


def decoded(value):
    return (value or b"").decode("utf-8", "replace")


def python_command(argv):
    return re.fullmatch(r"(?:py|pythonw?(?:\d+(?:\.\d+)?)?)(?:\.exe)?", Path(argv[0]).name, re.I)


def is_permission_error(error):
    return isinstance(error, PermissionError) or getattr(error, "winerror", None) == 5


def cleanup_workspace(temporary, checkout, scratch):
    try:
        temporary.cleanup()
    except PermissionError as exc:
        denied = Path(exc.filename) if exc.filename else None
        if (os.name != "nt" or scratch is None or denied is None or not denied.is_relative_to(scratch)
                or scratch.resolve() != scratch):
            raise
        # 샌드박스 계정이 만든 파일은 로그인 계정에서 읽거나 지우지 못할 수 있다.
        # 같은 쓰기 범위의 샌드박스에서 임시 파일만 정리한다.
        from .review_units import sandbox_executable
        argv = [sys.executable, "-I", "-S", "-c", WINDOWS_SCRATCH_CLEANUP, str(scratch)]
        try:
            sandbox = sandbox_executable(checkout, argv)
            command = [sandbox, "sandbox", *isolated_options(scratch), "--", *argv]
            with windows_gate():
                run = subprocess.run(command, cwd=scratch.parent, env=changes.git_env(),
                                     capture_output=True, timeout=30)
        except (GoalError, OSError, subprocess.TimeoutExpired) as cleanup:
            raise OSError(str(cleanup)) from exc
        if run.returncode:
            raise OSError(decoded(run.stderr).strip() or f"리뷰 임시 파일 정리 종료 코드: {run.returncode}") from exc
        temporary.cleanup()


@contextmanager
def workspace(checkout, head):
    checkout = Path(checkout).resolve()
    try:
        location = Path(tempfile.gettempdir()).resolve()
    except OSError as exc:
        reason = "review_sandbox_write_denied" if is_permission_error(exc) or unusable_temp(str(exc)) else "review_scratch_setup_failed"
        raise ReviewError(reason, message=str(exc), resume=RESUME_WRITE) from exc
    if location.is_relative_to(checkout) or location.is_relative_to((Path.home() / "Documents").resolve()):
        raise ReviewError("review_scratch_location_invalid", path=str(location),
                          resume="프로젝트와 사용자 Documents 외부에 있는 TEMP를 사용하여 같은 목표를 재개하세요.")
    temporary = scratch = None
    root = location
    try:
        try:
            temporary = tempfile.TemporaryDirectory(prefix="jal-review-", dir=location)
            root = Path(temporary.name)
            work, scratch = root / "review", root / "scratch"
            profile, temp = scratch / "profile", scratch / "temp"
            (profile / "Documents").mkdir(parents=True)
            temp.mkdir()
            env = changes.git_env()
            env.update(TEMP=str(temp), TMP=str(temp), HOME=str(profile), USERPROFILE=str(profile),
                       TMPDIR=str(temp), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
                       XDG_CACHE_HOME=str(profile / ".cache"))
            # Windows 프로그램이 프로필과 캐시 경로를 다시 조합할 때도 같은 임시 영역을 사용한다.
            if os.name == "nt":
                roaming, local = profile / "AppData" / "Roaming", profile / "AppData" / "Local"
                roaming.mkdir(parents=True)
                local.mkdir()
                (profile / ".cache").mkdir()
                env.update(APPDATA=str(roaming), LOCALAPPDATA=str(local), HOMEDRIVE=profile.drive,
                           HOMEPATH="\\" + str(profile.relative_to(profile.anchor)))
        except OSError as exc:
            reason = "review_sandbox_write_denied" if is_permission_error(exc) else "review_scratch_setup_failed"
            raise ReviewError(reason, path=str(exc.filename or root), message=str(exc), resume=RESUME_WRITE) from exc
        changes.git(checkout, "clone", "--no-local", "--no-checkout", str(checkout), str(work))
        changes.git(work, "fetch", "--no-tags", str(checkout), head)
        changes.git(work, "checkout", "--detach", head)
        yield work, scratch, env
    except BaseException as error:
        try:
            if temporary is not None:
                cleanup_workspace(temporary, checkout, scratch)
        except OSError as cleanup:
            if isinstance(error, ReviewError):
                raise ReviewError(error.reason, **error.detail, cleanup_path=str(root),
                                  cleanup_error=str(cleanup)) from error
            error.add_note(f"리뷰 임시 경로 정리 실패: {root}: {cleanup}")
        raise
    else:
        try:
            cleanup_workspace(temporary, checkout, scratch)
        except OSError as cleanup:
            raise ReviewError("review_scratch_cleanup_failed", path=str(root), message=str(cleanup)) from cleanup


def executable_path(argv, work):
    return work / (shutil.which(argv[0]) or argv[0])


def windows_paths(argv, work):
    executable = executable_path(argv, work)
    if not python_command(argv):
        return {executable: executable}, None
    roots = (executable.parent, executable.parent.parent)
    config = next((root / "pyvenv.cfg" for root in roots if (root / "pyvenv.cfg").is_file()), None)
    if not config:
        return {executable: executable.parent, executable.parent: executable.parent}, None
    venv = config.parent
    paths = {venv: venv, executable: venv, config: venv}
    site_packages = venv / "Lib/site-packages"
    module = site_packages / "pytest/__init__.py"
    if module.is_file():
        paths[module] = venv
    try:
        paths.update((path, venv) for path in sorted(site_packages.glob("*.pth")))
    except OSError:
        # 실제 읽기 권한은 아래 샌드박스 프로세스에서 검증한다.
        pass
    try:
        lines = config.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return paths, None
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "home" and value.strip():
            base = Path(value.strip().strip('"'))
            if not base.is_absolute():
                base = venv / base
            python = base / "python.exe"
            paths.update({base: base, python: base, base / "Lib/os.py": base})
            return paths, python
    return paths, None


def acl_details(paths):
    entries = {path: dict(path=str(path), grant_root=str(root)) for path, root in paths.items()}
    pth_groups, queries = {}, []
    for path in paths:
        if path.suffix.lower() == ".pth":
            pth_groups.setdefault(path.parent, []).append(path)
        else:
            queries.append((path, [path]))
    for parent, files in pth_groups.items():
        queries.append((parent / "*.pth" if len(files) > 1 else files[0], files))
    group_entry = re.compile(rf"(?i)(?:\\|\s){GROUP}:")
    for target, files in queries:
        try:
            run = subprocess.run(["icacls", str(target)], capture_output=True, timeout=15)
            output = (run.stdout or b"").decode("oem", "replace")
            error = (run.stderr or b"").decode("oem", "replace").strip()
            if len(files) == 1:
                observed = {target: [line.strip() for line in output.splitlines() if group_entry.search(line)]}
            else:
                observed, current = {}, None
                for line in output.splitlines():
                    match = re.match(r"^(\S.*\.pth)(?=\s|$)", line, re.I)
                    if match:
                        current = Path(match[1])
                        observed[current] = []
                    elif not line or not line[0].isspace():
                        current = None
                    if current is not None and group_entry.search(line):
                        observed[current].append(line.strip())
            for path in files:
                entry = entries[path]
                entry["exit_code"] = run.returncode
                if path in observed and (len(files) > 1 or not run.returncode):
                    acl = observed[path]
                    entry.update(acl=acl, inherited=any("(I)" in line for line in acl),
                                 inheritable=any("(OI)" in line and "(CI)" in line for line in acl))
                else:
                    entry["error"] = error or "ACL 조회 결과에 이 경로가 없습니다."
        except (OSError, subprocess.TimeoutExpired) as exc:
            for path in files:
                entries[path]["error"] = str(exc)
    return list(entries.values())


def grant_root(path, paths):
    if path in paths:
        return paths[path]
    return next((parent for parent in path.parents if paths.get(parent) == parent), path)


def acl_guidance(denied, root, work):
    if root.is_relative_to(work):
        return dict(path=str(denied), resume="격리된 리뷰 checkout의 읽기 권한을 복구한 뒤 같은 goal ID와 원문으로 재실행하세요.")
    rights = "(OI)(CI)RX" if root.is_dir() else "RX"
    guidance = dict(path=str(denied), grant_root=str(root), group=GROUP, minimum="RX",
                    inspect=f'icacls "{root}"', grant=f'icacls "{root}" /grant "{GROUP}:{rights}"',
                    remove=f'icacls "{root}" /remove:g "{GROUP}"',
                    resume="현재 ACL을 먼저 기록하세요. 기존 그룹 권한이 없을 때만 표시된 부여·해제 쌍을 사용하고, "
                           "기존 권한이 있으면 원래 ACL을 복원하세요. 권한 확인 후 같은 goal ID와 원문으로 재실행하세요.")
    if denied != root and not denied.is_dir():
        guidance.update(file_inspect=f'icacls "{denied}"',
                        file_grant=f'icacls "{denied}" /grant "{GROUP}:RX"',
                        file_remove=f'icacls "{denied}" /remove:g "{GROUP}"')
    return guidance


def windows_gate():
    anchor = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "review-sandbox"
    return host.attempt_lock(anchor, "codex-windows-review", wait=True)


def isolated_options(scratch):
    writable = json.dumps(scratch.as_posix(), ensure_ascii=False)
    profile = '{extends=":read-only", network={enabled=false}, filesystem={' + writable + '="write"}}'
    return ["-c", "permissions.jal_review=" + profile, "-P", "jal_review"]


def run_check(sandbox, argv, work, scratch, env, *, isolated, alternative=False):
    command = argv
    launcher_env = env
    gate = nullcontext()
    if not alternative:
        options = ["-P", ":read-only"]
        if os.name == "nt":
            gate = windows_gate()
        if isolated:
            options = isolated_options(scratch)
            if os.name == "nt":
                # Codex는 로그인 사용자의 경로로 샌드박스를 초기화하고 검사 자식에만 scratch 환경을 적용한다.
                launcher_env = changes.git_env()
                for key in WINDOWS_CHILD_ENV:
                    value = json.dumps(env[key], ensure_ascii=False)
                    options.extend(("-c", f"shell_environment_policy.set.{key}={value}"))
        command = [sandbox, "sandbox", *options, "--", *argv]
    with gate:
        try:
            return subprocess.run(command, cwd=work, env=launcher_env, capture_output=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise ReviewError("review_check_timeout", command=argv, stderr=decoded(exc.stderr)) from exc
        except OSError as exc:
            reason = "review_sandbox_unavailable" if not alternative and isinstance(exc, FileNotFoundError) else "review_launch_error"
            raise ReviewError(reason, command=argv, message=str(exc)) from exc


def unusable_temp(output):
    return re.search(r"(?m)^[ \t]*(?:E\s+)?(?:FileNotFoundError:\s*)?"
                     r"\[Errno 2\] No usable temporary directory found\b", output)


def error_path(value, work):
    value = value.split(" -> ", 1)[0].strip().strip("'\"")
    if "\\\\" in value[2:] and not value.startswith("\\\\?\\"):
        value = value.replace("\\\\", "\\")
    return work / value if value and not re.search(r'[<>|?*\x00-\x1f]', value) else None


def probe_record(output, prefix):
    for line in reversed(output.splitlines()):
        if line.startswith(prefix):
            try:
                record = json.loads(line[len(prefix):])
            except ValueError:
                continue
            if isinstance(record, dict):
                return record
    return {}


def permission_failure(output, work):
    failure = re.search(r"(?im)^[ \t]*(?:E\s+)?(?:PermissionError|OSError)\s*:\s*"
                        r"\[(?:WinError 5|Errno (?:1|13))\]([^\r\n]*)", output)
    if not failure:
        return None, None
    _, _, filename = failure[1].partition(": ")
    path = error_path(filename, work)
    # pytest와 Python이 표시한 이 예외의 소스 줄에서 실행 모드를 확인한다.
    traceback = re.split(r"(?m)^(?:Traceback \(most recent call last\):|_{3,}[^\n]*_{3,}\s*$)",
                         output[:failure.start()])[-1]
    frames = re.findall(r'(?m)^(?:[ \t]*File "[^\r\n]+", line \d+[^\r\n]*\r?\n[ \t]+|[ \t]*>[ \t]*)([^\r\n]+)',
                        traceback)
    if frames and re.match(r"raise\s+(?:PermissionError|OSError)\s*\(", frames[-1]):
        return None, None
    source = "\n".join(frames)
    if re.search(r"\b(?:write_text|write_bytes)\s*\(|"
                 r"\bos\.open\([^\n]*\bO_(?:WRONLY|RDWR|CREAT|TRUNC|APPEND)\b|"
                 r"(?:\b(?:open|open_func|(?:\w*Rotating)?FileHandler)\s*\([^\n]*?,\s*|"
                 r"(?<!\bio)(?<!\bos)(?<!\bbuiltins)(?<!\bcodecs)\.open\(\s*)"
                 r"(?:mode\s*=\s*)?['\"](?:[wax][bt+]*|r[bt]*\+[bt]*)['\"]|"
                 r"\blogging\.FileHandler\(\s*[^,()]+\)", source):
        return "write_file", path
    if re.search(r"\b(?:mkdir|makedirs|unlink|rename|replace|rmdir|touch|"
                 r"mkstemp|mkdtemp|TemporaryFile|NamedTemporaryFile)\s*\(", source):
        return "write", path
    if re.search(r"\b(?:read_text|read_bytes)\s*\(|"
                 r"\bopen\([^\n]*?['\"]r[bt]?['\"]|"
                 r"\bopen\(\s*['\"][^'\"]+['\"]\s*\)", source):
        return "read_file", path
    if re.search(r"\b(?:iterdir|listdir)\s*\(", source):
        return "read", path
    return "unknown", path


def windows_failure(exit_code, stdout, stderr, argv, work, paths, *, scratch, invoked, probe, launch_only):
    output = stderr + "\n" + stdout
    sandbox_error = re.search(r"(?im)^(?:Error:[ \t]*)?windows sandbox failed: ([^\r\n]*)", output)
    launch = (re.search(r"CreateProcess(?:AsUser|WithLogon)?W failed:\s*(\d+)", sandbox_error[1], re.I)
              if sandbox_error else None)
    missing_base = None
    if exit_code == 103 and (python_command(invoked) or Path(invoked[0]).stem.lower() == "pytest"):
        missing_base = re.search(r"(?im)^(?:No Python at[ \t]+([^\r\n]+)|"
                                 r"did not find executable at[ \t]+'([^\r\n]+?)':[^\r\n]*)\r*$", output)
    if sandbox_error and (not launch or launch[1] != "5"):
        return "review_sandbox_launch_error_reported", {}
    if (launch or missing_base) and paths is None:
        paths, _ = windows_paths(argv, work)
    if launch:
        denied = executable_path(invoked, work)
    elif missing_base:
        denied = error_path(missing_base[1] or missing_base[2], work)
        if denied is None or not denied.is_file():
            return "review_sandbox_launch_error_reported", dict(path=str(denied) if denied else None)
    elif launch_only:
        return None, {}
    else:
        operation, denied = permission_failure(stderr, work)
        if operation is None:
            operation, denied = permission_failure(stdout, work)
        if probe:
            error = probe_record(stderr, PROBE_ERROR)
            if error:
                operation, denied = error["operation"], work / error["path"]
        if denied is not None and operation in ("read_file", "write_file"):
            try:
                if denied.is_dir():
                    return "review_check_failed", dict(permission_path=str(denied))
            except OSError:
                # 호스트에서도 종류를 확인할 수 없는 경로는 기존 접근 오류로 진단한다.
                pass
        if operation in ("write", "write_file") or (scratch is not None and unusable_temp(output) and
                                                     str(scratch).casefold() in output.replace("\\\\", "\\").casefold()):
            detail = dict(resume=RESUME_WRITE)
            if denied is not None or scratch is not None:
                detail["path"] = str(denied or scratch)
            return "review_sandbox_write_denied", detail
        if denied is None:
            return "review_check_failed", {}
        if paths is None:
            paths, _ = windows_paths(argv, work)
        if operation not in ("read", "read_file") and denied not in paths:
            return "review_check_failed", dict(permission_path=str(denied))
    root = grant_root(denied, paths)
    guidance = acl_guidance(denied, root, work)
    return "review_sandbox_access_denied", dict(guidance, acl=acl_details({**paths, denied: root}))


def check_failure(run, argv, work, paths=None, *, scratch=None, alternative=False, invoked=None,
                  probe=False, launch_only=False):
    stderr, stdout = decoded(run.stderr), decoded(run.stdout)
    detail = dict(command=argv, exit_code=run.returncode, stderr=stderr)
    if stdout and not alternative:
        detail["stdout"] = stdout
    reason = "review_check_failed"
    if os.name == "nt" and not alternative:
        reason, diagnostic = windows_failure(run.returncode, stdout, stderr, argv, work, paths,
                                             scratch=scratch, invoked=invoked or argv, probe=probe,
                                             launch_only=launch_only)
        if reason is None:
            return
        detail.update(diagnostic)
        if invoked and invoked[0] != argv[0]:
            detail["executable"] = invoked[0]
    raise ReviewError(reason, **detail)


def preflight(checkout, head, argv):
    from .review_units import TEXT_CHECKS, sandbox_executable, validate_text_argv
    if argv[0] in TEXT_CHECKS:
        try:
            validate_text_argv(argv)
        except GoalError as exc:
            raise ReviewError(str(exc), command=argv, head_sha=head) from exc
        return dict(command=argv, head_sha=head, status="ready", mode="git-text")
    sandbox = sandbox_executable(checkout, argv)
    with workspace(checkout, head) as (work, scratch, env):
        prefix, pytest_args = [], []
        if python_command(argv):
            prefix = [argv[0]]
            for index in range(1, len(argv) - 1):
                if argv[index] in ("-c", "--"):
                    break
                if argv[index] == "-m":
                    if argv[index + 1] == "pytest":
                        prefix = argv[:index]
                        pytest_args = argv[:index + 2]
                    break
        elif Path(argv[0]).stem.lower() == "pytest":
            pytest_args = [argv[0]]
            entry = executable_path(argv, work)
            python = entry.with_name("python.exe" if os.name == "nt" else "python")
            if python.is_file():
                prefix = [str(python)]
        startup = None
        if os.name == "nt" and not python_command(argv) and not pytest_args:
            run = run_check(sandbox, argv, work, scratch, env, isolated=True)
            if run.returncode:
                # 바뀌기 전 소스의 검사 결과와 실제 프로세스 기동 실패를 구분한다.
                check_failure(run, argv, work, scratch=scratch, launch_only=True)
            startup = dict(command=argv, exit_code=run.returncode)
        probe = [*(prefix or [sys.executable]), "-c", PROBE]
        paths, home_python = windows_paths(probe, work) if os.name == "nt" else ({}, None)
        pth_dirs = sorted({str(path.parent) for path in paths if path.suffix.lower() == ".pth"})
        probe.append(json.dumps(pth_dirs, ensure_ascii=False))
        probe.extend(str(path) for path in paths if path.suffix.lower() != ".pth" and path.is_file())
        run = run_check(sandbox, probe, work, scratch, env, isolated=True)
        if run.returncode:
            check_failure(run, argv, work, paths, scratch=scratch, invoked=probe, probe=True)
        observed = probe_record(decoded(run.stdout), PROBE_RESULT)
        if paths and observed:
            for value in observed["paths"]:
                path = Path(value)
                paths.setdefault(path, grant_root(path, paths))
            if home_python is None and observed.get("base_executable") and python_command(probe):
                base = Path(observed["base_executable"])
                if base != executable_path(probe, work):
                    home_python = base
        if home_python is not None:
            command = [str(home_python), "-I", "-S", "-c", "pass"]
            run = run_check(sandbox, command, work, scratch, env, isolated=True)
            if run.returncode:
                check_failure(run, argv, work, paths, scratch=scratch, invoked=command)
        result = dict(command=argv, head_sha=head, status="ready", acl=acl_details(paths))
        if home_python is not None:
            result["base_python"] = dict(command=command, exit_code=run.returncode)
        if startup is not None:
            result["startup"] = startup
        if pytest_args:
            collect = [*argv] if "--collect-only" in argv else [*pytest_args, "--collect-only", *argv[len(pytest_args):]]
            run = run_check(sandbox, collect, work, scratch, env, isolated=True)
            # 계획의 파일이 아직 없다면 현재 checkout에서 수집 가능한 테스트를 확인한다.
            if run.returncode == 4 and re.search(r"(?im)^ERROR: (?:file or directory not found|not found):", decoded(run.stderr)):
                collect = [*pytest_args, "--collect-only"]
                run = run_check(sandbox, collect, work, scratch, env, isolated=True)
            if run.returncode not in (0, 5):
                check_failure(run, collect, work, paths, scratch=scratch)
            result["collection"] = dict(command=collect, exit_code=run.returncode, stdout=decoded(run.stdout))
        return result


def doctor(checkout, request):
    fields(request, ("commands",))
    commands = [verification_argv(argv) for argv in array(request["commands"])]
    head = changes.git(checkout, "rev-parse", "--verify", "HEAD").decode().strip()
    results = []
    for argv in commands:
        try:
            results.append(preflight(checkout, head, argv))
        except ReviewError as exc:
            results.append(dict(command=argv, status="blocked", reason=exc.reason, diagnostic=exc.detail))
    return dict(head_sha=head, checks=results)
