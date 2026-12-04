"""프로젝트 로컬 제출 자료만 제외하는 멱등 관리 블록."""
from pathlib import Path

BLOCK = b"# JalHarness project-local submissions\n/.jal-harness/submissions/\n/.jal-harness/submission-archive/\n/.jal-harness/submission-policy.json\n/.jal-harness/submission-discovery.json\n/.ai_planning/knowledge/outbox/*\n!/.ai_planning/knowledge/outbox/.gitkeep\n# End JalHarness project-local submissions\n"


def change(root):
    path = Path(root) / '.gitignore'
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('.gitignore가 안전한 일반 파일이 아닙니다.')
    current = path.read_bytes() if path.exists() else None
    if current is None:
        return None, BLOCK
    text = current.decode('utf-8')
    if BLOCK.decode() in text.replace('\r\n', '\n'):
        return current, None
    if '# JalHarness project-local submissions' in text:
        raise ValueError('기존 JalHarness ignore 블록과 충돌합니다.')
    newline = b'\r\n' if b'\r\n' in current else b'\n'
    prefix = current + (newline if current and not current.endswith(b'\n') else b'')
    return current, prefix + newline + BLOCK.replace(b'\n', newline)
