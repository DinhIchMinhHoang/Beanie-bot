"""Offline checks for the CI/CD workflow and deploy scripts."""
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = os.path.join(ROOT, ".github", "workflows", "ci-cd.yml")
BASH = shutil.which("bash")


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _job_block(text, job):
    m = re.search(rf"^  {job}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", text, re.S | re.M)
    assert m, job
    return m.group(1)


@pytest.mark.skipif(BASH is None, reason="bash not available")
@pytest.mark.parametrize("script", ["deploy.sh", "server_setup.sh"])
def test_bash_syntax(script):
    r = subprocess.run([BASH, "-n", os.path.join(ROOT, "scripts", script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_workflow_yaml_parses():
    yaml = pytest.importorskip("yaml", reason="PyYAML not installed")
    data = yaml.safe_load(_read(".github", "workflows", "ci-cd.yml"))
    assert set(data["jobs"]) == {"test", "build", "deploy"}
    assert data["jobs"]["deploy"]["environment"] == "production"


def test_old_workflow_removed():
    assert not os.path.exists(os.path.join(ROOT, ".github", "workflows", "deploy.yml"))


def test_workflow_static_security():
    text = _read(".github", "workflows", "ci-cd.yml")
    assert "pull_request_target" not in text
    assert "StrictHostKeyChecking no" not in text and "StrictHostKeyChecking=no" not in text
    assert "accept-new" not in text
    assert not re.search(r"echo\s+.*\$\{\{\s*secrets", text)
    assert re.search(r"^permissions:\n  contents: read", text, re.M)
    assert "secrets." not in _job_block(text, "test")
    assert "secrets.DEPLOY_SSH_KEY" not in _job_block(text, "build")
    assert "github.event_name != 'pull_request'" in _job_block(text, "deploy")
    for img in re.findall(r"ghcr\.io/[\w./-]+", text):
        assert img == img.lower()


def test_build_job_never_on_pull_request():
    cond = re.search(r"^    if: >-\n((?:      .*\n)+)", _job_block(_read(".github", "workflows", "ci-cd.yml"), "build"), re.M).group(1)
    assert "push" in cond and "pull_request" not in cond


def _valid_tag(tag):
    if BASH is None:
        pytest.skip("bash not available")
    script = os.path.join(ROOT, "scripts", "deploy.sh")
    r = subprocess.run(
        [BASH, "-c", 'source "$1"; valid_tag "$2"', "_", script, tag],
        capture_output=True, text=True,
    )
    return r.returncode == 0


def _call(fn, arg):
    if BASH is None:
        pytest.skip("bash not available")
    script = os.path.join(ROOT, "scripts", "deploy.sh")
    r = subprocess.run([BASH, "-c", 'source "$1"; "$2" "$3"', "_", script, fn, arg], capture_output=True, text=True)
    return r.returncode == 0


def test_digest_regex():
    assert _call("valid_digest", "sha256:" + "a1" * 32)
    assert not _call("valid_digest", "sha256:" + "A1" * 32)
    assert not _call("valid_digest", "sha256:abc")
    assert not _call("valid_digest", "sha256:" + "a" * 64 + "; id")


def test_workflow_user_digest_regex_present():
    text = _read(".github", "workflows", "ci-cd.yml")
    assert "^[A-Za-z0-9-]{1,39}$" in text
    assert "^sha256:[a-f0-9]{64}$" in text
    user_re = re.compile(r"^[A-Za-z0-9-]{1,39}$")
    assert user_re.match("Dinh-Ich") and not user_re.match("a;b") and not user_re.match("a" * 40)


def test_workflow_guards():
    text = _read(".github", "workflows", "ci-cd.yml")
    for job in ("build", "deploy"):
        assert "github.ref == 'refs/heads/main'" in _job_block(text, job)
    assert "timeout-minutes: 20" in _job_block(text, "deploy")
    assert text.count("uses: actions/checkout@") == text.count("persist-credentials: false")
    assert "ServerAliveInterval 15" in text and "ServerAliveCountMax 4" in text
    assert "setsid nohup bash scripts/deploy.sh" in text and "deploy.result" in text
    assert "inputs.tag != ''" in _job_block(text, "deploy")


def test_deploy_script_static():
    text = _read("scripts", "deploy.sh")
    assert "trap '' HUP PIPE" in text
    log_fn = re.search(r"^log\(\) \{.*?^\}", text, re.S | re.M).group(0)
    assert "tee" not in log_fn
    assert "docker compose ps -aq bot" in text
    assert "flock -n" in text and "timeout 120" in text


_SIM = r'''
source "$1"; cd "$2"
sleep() { :; }
HEALTH_TIMEOUT=3
docker() {
  case "$1 $2" in
    "compose up") echo "up $*|$BOT_TAG" >> calls; [[ "$*" == *" bot" && " $UP_FAIL " == *" $BOT_TAG "* ]] && return 1; return 0;;
    "compose stop"|"compose logs") return 0;;
    "compose ps") echo cid1; return 0;;
    "rmi "*|"rmi"*) echo "rmi $2" >> calls; return 0;;
    "images "*) printf '%s\n' "id3 sha-c" "id2 sha-b" "id1 sha-a" "id3 latest" "id0 sha-z"; return 0;;
  esac
  if [[ "$1" == inspect ]]; then
    case "$*" in
      *State.Status*) echo running;;
      *Health*) [[ " $UNHEALTHY " == *" $BOT_TAG "* ]] && echo unhealthy || echo healthy;;
      *State.Running*) echo true;;
    esac
  fi
  return 0
}
'''


def _sim(tmp_path, tail, **env):
    if BASH is None:
        pytest.skip("bash not available")
    script = os.path.join(ROOT, "scripts", "deploy.sh")
    full = {**os.environ, "UP_FAIL": "", "UNHEALTHY": "", **env}
    r = subprocess.run([BASH, "-c", _SIM + tail, "_", script, tmp_path.as_posix()],
                       capture_output=True, text=True, env=full)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    log = (tmp_path / "deploy.log").read_text() if (tmp_path / "deploy.log").exists() else ""
    return r, calls, log


_RUN = 'TAG=new; CURRENT_TAG=old; if switch_and_verify; then echo RC=0; else echo RC=1; fi'


def test_sim_success(tmp_path):
    r, calls, _ = _sim(tmp_path, _RUN)
    assert "RC=0" in r.stdout, r.stderr
    assert "|new" in calls and "|old" not in calls


def test_sim_up_fails_rollback_ok(tmp_path):
    r, calls, log = _sim(tmp_path, _RUN, UP_FAIL="new")
    assert "RC=1" in r.stdout, r.stderr
    assert "rollback to old result=OK" in log


def test_sim_up_and_rollback_fail(tmp_path):
    r, calls, log = _sim(tmp_path, _RUN, UP_FAIL="new old")
    assert "RC=1" in r.stdout, r.stderr
    assert "ROLLBACK FAILED" in log and "final state:" in log


def test_sim_unhealthy_rolls_back(tmp_path):
    r, calls, log = _sim(tmp_path, _RUN, UNHEALTHY="new")
    assert "RC=1" in r.stdout, r.stderr
    assert "result=UNHEALTHY" in log and "rollback to old result=OK" in log


def test_sim_prune_counts_image_ids(tmp_path):
    r, calls, _ = _sim(tmp_path, 'TAG=sha-c; PREVIOUS_TAG=sha-b; prune_images; echo done')
    assert "done" in r.stdout, r.stderr
    assert "rmi ghcr.io/dinhichminhhoang/beanie-bot:sha-z" in calls
    assert "sha-a" not in calls and "sha-b" not in calls and "sha-c" not in calls and "latest" not in calls


def test_deploy_env_switches_static():
    text = _read("scripts", "deploy.sh")
    assert "DEPLOY_DIR" in text and "DEPLOY_SKIP_PULL" in text and "HEALTH_TIMEOUT:-150" in text


def test_sim_skip_pull_requires_local_image(tmp_path):
    ok = _sim(tmp_path, 'DEPLOY_SKIP_PULL=1; TAG=x; DIGEST=; pull_image; echo RC=$?')[0]
    assert "RC=0" in ok.stdout, ok.stderr
    r = _sim(tmp_path, 'docker() { return 1; }; DEPLOY_SKIP_PULL=1; TAG=x; DIGEST=; pull_image || echo RC=1')[0]
    assert "RC=1" in r.stdout, r.stderr


def test_deploy_tag_regex():
    assert _valid_tag("sha-abc123")
    assert _valid_tag("latest")
    assert not _valid_tag("x; rm -rf /")
    assert not _valid_tag("")
    assert not _valid_tag("a" * 129)
    assert not _valid_tag("$(id)")
