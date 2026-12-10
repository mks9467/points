from qrsearch.browser import PROFILE_IN_USE, Browser
from qrsearch.config import Config


def test_launch_failures_explain_the_fix(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.data_dir = tmp_path / "data"
    b = Browser(cfg)
    in_use = RuntimeError("Target page, context or browser has been closed\n[pid=7][err] Failed to create a "
                          "ProcessSingleton for your profile directory. Aborting now to avoid profile corruption.")
    assert PROFILE_IN_USE.search(str(in_use))
    assert "already in use" in b._launch_help(in_use)
    missing = RuntimeError("BrowserType.launch_persistent_context: Executable doesn't exist at /x/chrome\n╔══╗")
    assert not PROFILE_IN_USE.search(str(missing))
    msg = b._launch_help(missing, tried_channel="chrome")
    assert "Install Google Chrome" in msg and "playwright install chromium" in msg and "╔" not in msg
    cfg.browser.channel = ""
    assert "playwright install chromium" in b._launch_help(missing)
    cfg.browser.executable_path = "/opt/custom/chrome"
    assert "/opt/custom/chrome" in b._launch_help(missing)
