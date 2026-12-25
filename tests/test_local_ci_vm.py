"""local_ci/vm 腳本的靜態檢查。不需要 Hyper-V，也不會改動系統。"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

VM = Path(__file__).resolve().parent.parent / "local_ci" / "vm"
PS_FILES = sorted([*VM.glob("*.ps1"), *VM.glob("*.psd1")])
PWSH = [p for p in (shutil.which("pwsh"), shutil.which("powershell")) if p]


def ps(exe, script):
    return subprocess.run(
        [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )


@pytest.mark.parametrize("path", [p for p in PS_FILES if p.name != "config.local.psd1"], ids=lambda p: p.name)
def test_powershell_files_have_bom(path):
    # Windows PowerShell 5.1 沒有 BOM 就會用系統內碼讀檔，中文會變亂碼甚至解析失敗。
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
def test_powershell_files_parse(exe):
    script = (
        "$bad=0; Get-ChildItem '%s' -Include *.ps1,*.psd1 -Recurse | ForEach-Object { $e=$null; $t=$null;"
        "[void][Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$t,[ref]$e);"
        "if($e.Count){$bad=1; \"$($_.Name): $($e[0].Message)\"} }; exit $bad" % VM
    )
    r = ps(exe, script)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
@pytest.mark.parametrize("a,b,expected", [
    ("10.0.0.0/8", "10.231.77.0/24", True),
    ("10.231.77.0/24", "10.0.0.0/8", True),
    ("10.231.76.0/24", "10.231.77.0/24", False),
    ("192.0.2.0/24", "10.231.77.0/24", False),
    ("10.231.77.10/32", "10.231.77.0/24", True),
    ("0.0.0.0/0", "10.231.77.0/24", True),
])
def test_prefix_overlap(exe, a, b, expected):
    r = ps(exe, f". '{VM / 'common.ps1'}'; Test-PrefixOverlap '{a}' '{b}'")
    assert r.stdout.strip() == str(expected), r.stdout + r.stderr


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
def test_native_failure_is_not_swallowed(exe):
    code = f"\"{sys.executable}\""
    ok = ps(exe, f". '{VM / 'common.ps1'}'; Invoke-Native {code} @('-c','import sys;sys.stderr.write(str(7))'); 'after'")
    assert ok.returncode == 0 and "after" in ok.stdout, ok.stdout + ok.stderr
    bad = ps(exe, f". '{VM / 'common.ps1'}'; Invoke-Native {code} @('-c','import sys;sys.exit(3)'); 'after'")
    assert bad.returncode != 0 and "after" not in bad.stdout


def test_cloud_init_yaml_and_isolation_settings():
    text = (VM / "guest" / "user-data").read_text(encoding="utf-8")
    assert text.startswith("#cloud-config\n")
    d = yaml.safe_load(text)
    users = {u["name"]: u for u in d["users"]}
    assert set(users) == {"ciadm", "ci-ctl", "ci-run"}
    assert "sudo" not in users["ci-run"] and "sudo" not in users["ci-ctl"]
    assert d["ssh_pwauth"] is False
    files = {f["path"]: f["content"] for f in d["write_files"]}
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"):
        assert net in files["/etc/nftables.conf"]
        assert net in (VM / "30-create-vm.ps1").read_text(encoding="utf-8-sig")
    # 預先寫入的 nftables.conf 會和套件內建的設定檔衝突，沒有這個選項安裝會中止。
    assert "--force-confold" in files["/usr/local/sbin/gs-ci-bootstrap"]


def test_network_config_is_valid_after_substitution():
    t = (VM / "guest" / "network-config").read_text(encoding="utf-8")
    t = t.replace("@@GUEST_IP@@", "10.231.77.10/24").replace("@@HOST_IP@@", "10.231.77.1").replace("@@DNS@@", "1.1.1.1, 8.8.8.8")
    assert "@@" not in t
    nic = yaml.safe_load(t)["ethernets"]["nic0"]
    assert nic["addresses"] == ["10.231.77.10/24"] and nic["nameservers"]["addresses"] == ["1.1.1.1", "8.8.8.8"]


def test_verify_uses_the_required_act_flags():
    t = (VM / "guest" / "verify.sh").read_text(encoding="utf-8")
    for flag in ("--container-daemon-socket -", "--network gsci-probe", "--container-options-policy restrict",
                 "--pull=false", "--no-cache-server", "--rm"):
        assert flag in t


def test_no_real_lan_address_in_public_repo():
    root = VM.parent
    for p in root.rglob("*"):
        if p.is_file() and p.name != "config.local.psd1" and "__pycache__" not in p.parts:
            for ip in re.findall(r"\b(?:192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b", p.read_text(encoding="utf-8-sig")):
                assert ip.endswith(".0.0"), f"{p.name} 含有具體的內網位址"


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
def test_only_owned_directory_may_be_removed(exe, tmp_path):
    foreign, owned = tmp_path / "foreign", tmp_path / "owned"
    foreign.mkdir()
    owned.mkdir()
    (owned / ".created-by-gs-local-ci").write_text("gs-ci")
    for path, allowed in ((foreign, False), (owned, True), (tmp_path / "missing", True)):
        r = ps(exe, f". '{VM / 'common.ps1'}'; Assert-OwnedDir '{path}'; 'allowed'")
        assert ("allowed" in r.stdout) is allowed, r.stdout + r.stderr


def test_remove_checks_ownership_before_deleting():
    t = (VM / "90-remove-vm.ps1").read_text(encoding="utf-8-sig")
    assert t.index("Assert-OwnedDir") < min(t.index(c) for c in ("Stop-VM", "Remove-VM ", "Remove-Item"))


def test_verify_checks_host_layer_and_restores_firewall():
    t = (VM / "guest" / "verify.sh").read_text(encoding="utf-8")
    assert "nft flush chain inet gsci output" in t
    assert "nft -f /etc/nftables.conf" in t[t.index("cleanup() {"):t.index("trap cleanup EXIT")]
    v = (VM / "40-verify.ps1").read_text(encoding="utf-8-sig")
    assert "gs-ci-block-guest-to-host" in v and "Get-VMNetworkAdapterAcl" in v and "vEthernet*" in v
    assert "--blocked" not in v   # 內網位址只從標準輸入傳


def test_container_cannot_reach_guest_through_loopback():
    t = (VM / "guest" / "user-data").read_text(encoding="utf-8")
    out = t[t.index("chain output"):]
    assert out.index('meta skuid "ci-run" ip daddr @private4') < out.index('oifname "lo" accept')


def test_verify_never_lets_root_write_in_ci_run_home():
    t = (VM / "guest" / "verify.sh").read_text(encoding="utf-8")
    assert "as_run mktemp -d /home/ci-run/" in t
    assert not re.search(r'chown[^\n]*\$work|>\s*"\$work', t)


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
def test_removal_only_trusts_recorded_ids(exe, tmp_path):
    (tmp_path / "vm").mkdir()
    common = f". '{VM / 'common.ps1'}'; $r = '{tmp_path}'; "
    r = ps(exe, common + "Add-OwnedRecord $r 'vm' 'id-1'; $o = Get-OwnedRecord $r; Assert-OwnedId 'x' 'id-1' $o.vm; \"ok [$($o.switch)]\"")
    assert "ok []" in r.stdout, r.stdout + r.stderr
    for actual, recorded in (("id-2", "$o.vm"), ("id-1", "$o.switch")):
        r = ps(exe, common + f"$o = Get-OwnedRecord $r; Assert-OwnedId 'x' '{actual}' {recorded}; 'allowed'")
        assert "allowed" not in r.stdout


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
@pytest.mark.parametrize("used,expected", [
    ("'00-15-5D-0A-0B-00'", "[00155D0A0B01]"),
    ("'00-15-5D-0A-0B-00','00-15-5D-0A-0B-07'", "[00155D0A0B08]"),
    ("'00-15-5D-0A-0C-00','',$null", "[]"),
    ("'00-15-5D-0A-0B-FF'", "已用到最後一個"),
])
def test_mac_pool_skips_addresses_in_use(exe, used, expected):
    # Default Switch 會佔用配發範圍的第一個 MAC，沒避開就建不出交換器（0x800700B7）。
    r = ps(exe, "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                f". '{VM / 'common.ps1'}'; try {{ \"[$(Get-FreeMacMinimum '00155D0A0B00' '00155D0A0BFF' @({used}))]\" }} catch {{ $_.Exception.Message }}")
    assert expected in r.stdout, r.stdout + r.stderr


def test_mac_pool_is_set_after_prechecks_and_restored():
    create = (VM / "30-create-vm.ps1").read_text(encoding="utf-8-sig")
    assert create.index("FreePhysicalMemory") < create.index("Set-VMHost") < create.index("New-VMSwitch -Name")
    remove = (VM / "90-remove-vm.ps1").read_text(encoding="utf-8-sig")
    assert remove.index("Assert-OwnedDir") < remove.index("Set-VMHost")


def test_dispatcher_install_files():
    g = VM / "guest"
    rules = [x for x in (g / "gsci.sudoers").read_text(encoding="utf-8").splitlines() if x and not x.startswith("#")]
    assert rules == ['ci-ctl ALL=(ci-run) NOPASSWD: /opt/gsci/bin/gsci-exec ""']   # 只有一條，不能帶參數、不能變成 root
    unit = (g / "gsci-dispatcher.service").read_text(encoding="utf-8")
    assert "User=ci-ctl\n" in unit and "KillMode=process\n" in unit and "NoNewPrivileges" not in unit
    sh = (g / "install-dispatcher.sh").read_text(encoding="utf-8")
    assert sh.index("visudo -cf") < sh.index("/etc/sudoers.d/gsci") and "systemctl enable" not in sh and "systemctl start" not in sh
    assert (g / "gsci-exec").read_bytes().startswith(b"#!/usr/bin/python3 -I\n")
    for f in ("gsci.sudoers", "gsci-dispatcher.service", "install-dispatcher.sh", "gsci-exec", "local-ci", "migrate.sh"):
        assert b"\r" not in (g / f).read_bytes()


@pytest.mark.parametrize("exe", PWSH, ids=lambda p: Path(p).stem)
def test_seed_iso_keeps_file_names(exe, tmp_path):
    # cloud-init 靠標籤與檔名找設定；檔名被縮成 8.3 就讀不到。
    keys, src, iso = tmp_path / "keys", tmp_path / "seed", tmp_path / "seed.iso"
    keys.mkdir()
    src.mkdir()
    (keys / "ciadm.pub").write_text("ssh-ed25519 TESTKEY gs-ci-admin\n", encoding="ascii")
    r = ps(exe, f". '{VM / 'common.ps1'}'; $c = Import-PowerShellDataFile '{VM / 'config.psd1'}'; $c.Root = '{tmp_path}'; "
                f"Write-SeedFiles $c '{src}'; New-SeedIso '{src}' '{iso}'")
    assert r.returncode == 0, r.stdout + r.stderr
    data = iso.read_bytes()
    assert data[0x8001:0x8006] == b"CD001" and b"CIDATA" in data[0x8000:0x8800]
    for name in ("user-data", "meta-data", "network-config"):
        assert name.encode("utf-16-be") in data
    assert b"ssh-ed25519 TESTKEY" in data and b"@@" not in data


def test_rebuild_checks_before_touching_and_can_go_back():
    s = (VM / "80-rebuild.ps1").read_text(encoding="utf-8-sig")
    body, undo = s.split("} catch {\n    $code = 1" if "\r\n" not in s else "} catch {\r\n    $code = 1")
    order = ["Assert-OwnedId", "Test-Path $pending", "$Scheduled -and", "runner.txt", "same-config", "'-HostOnly'", "Convert-VHD", "local-ci hold", "$m busy",
             "$m freeze", "$m export", "Write-Utf8Lf $pending", "Stop-VM", "Set-VmDisk $disk", "Start-VM", "'40-verify.ps1')   #",
             "--load", "60-install-dispatcher.ps1'", "$m import", "$after -ne $before", "Remove-Item $pending", "systemctl start", "local-ci release", "Remove-Item }"]
    body = body[body.index("$lock = "):]
    at = [body.index(x) for x in order]
    assert at == sorted(at)
    back = s[s.index("function Restore-OldDisk"):s.index("$lock = ")]
    assert back.index("Set-VmDisk $p[0]") < back.index("Start-VM") < back.index("Remove-Item $f") < back.index("Remove-Item $pending")
    assert undo.index("Restore-OldDisk") < undo.index("$m thaw")
    last = undo.split("finally")[1]
    assert "Remove-Item $box -Recurse" in last   # 匯出的 token 一定要刪
    assert "-not (Test-Path $pending)) { Remove-Item \"$hosts.prev\" }" in last   # 換回舊磁碟前要留著舊的主機金鑰
    swap = s[s.index("function Set-VmDisk"):s.index("function Restore-OldDisk")]
    where = dict(re.findall(r"(Add-VM\w+) .*?-ControllerLocation (\d)", swap))
    assert where["Add-VMDvdDrive"] != where["Add-VMHardDiskDrive"]   # 同一個位置換類型會讓 Hyper-V 指令出錯


def test_every_guest_connection_detects_a_dead_link():
    assert "ServerAliveInterval" in (VM / "common.ps1").read_text(encoding="utf-8-sig")
    for p in VM.glob("*.ps1"):
        s = p.read_text(encoding="utf-8-sig")
        if p.name != "common.ps1" and ("ssh.exe" in s or "scp.exe" in s):
            assert "Get-CiSsh $cfg" in s and "keys\\ciadm'), '-o'" not in s, p.name
    assert "status --wait" not in (VM / "40-verify.ps1").read_text(encoding="utf-8-sig")
