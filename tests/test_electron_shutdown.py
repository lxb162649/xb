"""执行渲染后的主进程脚本，验证主动关停与真正异常退出的区别。"""

import shutil
import subprocess

import pytest

from xb.utils.template_engine import TemplateEngine

SCRIPT = r"""
const assert = require('assert/strict');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const { EventEmitter } = require('events');
const source = fs.readFileSync(process.argv[1], 'utf8');
const platform = process.argv[2];

async function launch() {
    const app = new EventEmitter(), child = new EventEmitter(), proc = new EventEmitter();
    const errors = [], kills = [], windows = [], timers = new Map();
    let timerId = 0;
    app.isPackaged = true;
    app.setPath = () => {};
    app.whenReady = () => Promise.resolve();
    app.quit = () => app.emit('before-quit');
    child.pid = 12345;
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    proc.platform = platform;
    proc.env = { APPDATA: 'C:/fixture/config' };
    proc.resourcesPath = '/fixture/resources';
    proc.kill = (pid, signal) => {
        if (signal === 0) throw new Error('模拟进程组已退出');
        kills.push({ pid, signal });
        child.emit('exit', null, signal);
    };
    class Window {
        constructor() {
            this.webContents = new EventEmitter();
            this.webContents.setZoomFactor = () => {};
            windows.push(this);
        }
        loadURL() {}
        close() { app.emit('window-all-closed'); }
    }
    const stubs = {
        electron: {
            app, BrowserWindow: Window, ipcMain: new EventEmitter(),
            Menu: { setApplicationMenu() {} },
            session: { defaultSession: { clearCache: () => Promise.resolve() } },
            dialog: { showErrorBox: (...args) => errors.push(args) },
        },
        child_process: {
            spawn: () => child,
            execFileSync: (cmd, args) => {
                kills.push({ cmd, args });
                child.emit('exit', 1, null);
            },
        },
        fs: { existsSync: () => true, readFileSync: () => '' },
        path, os: { homedir: () => '/fixture' },
        'js-yaml': { load: () => ({ ports: { backend: 19001 } }) },
    };
    vm.runInNewContext(source, {
        require: name => { assert.ok(name in stubs, name); return stubs[name]; },
        process: proc, __dirname: '/fixture/electron',
        console: { log() {}, warn() {}, error() {} },
        setTimeout: fn => { timers.set(++timerId, fn); return timerId; },
        clearTimeout: id => timers.delete(id),
        Atomics, Int32Array, SharedArrayBuffer, Date,
    });
    await Promise.resolve();
    return { app, child, proc, errors, kills, windows, timers,
        ready: () => child.stdout.emit('data', Buffer.from('应用启动完成')) };
}

(async () => {
    let h = await launch();
    h.ready();
    h.windows[0].close();
    assert.equal(h.errors.length, 0, '正常关窗不应提示后端异常');
    assert.equal(h.kills.length, 1);
    if (platform === 'win32') {
        assert.equal(h.kills[0].cmd, 'taskkill');
        assert.deepEqual(Array.from(h.kills[0].args), ['/PID', '12345', '/T', '/F']);
    } else {
        assert.deepEqual(h.kills[0], { pid: -12345, signal: 'SIGTERM' });
    }
    h.proc.emit('exit');
    h.app.quit();
    assert.equal(h.kills.length, 1, '重复退出不能重复清理');

    h = await launch();
    const lateTimeout = [...h.timers.values()][0];
    h.app.quit();
    h.ready();
    h.child.emit('error', new Error('退出后的迟到事件'));
    lateTimeout();
    assert.equal(h.windows.length, 0, '退出后收到启动信号不能重开窗口');
    assert.equal(h.errors.length, 0, '退出后的迟到事件不能误报');

    for (const code of [0, 1]) {
        h = await launch();
        h.ready();
        h.child.emit('exit', code, null);
        assert.equal(h.errors.length, 1, '真实运行中退出必须且只提示一次');
        assert.equal(h.errors[0][0], '后端已退出');
    }
    h = await launch();
    h.child.emit('exit', 1, null);
    assert.equal(h.errors.length, 1);
    assert.equal(h.errors[0][0], '应用启动失败');

    h = await launch();
    h.child.emit('error', new Error('无法启动'));
    assert.equal(h.errors.length, 1, '无法启动仍需提示');
    h = await launch();
    [...h.timers.values()][0]();
    assert.equal(h.errors.length, 1, '启动超时不能再叠加退出错误');
    assert.ok(h.errors[0][1].includes('60 秒'));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.parametrize("enable_terminal", [False, True])
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_backend_shutdown_events(tmp_path, enable_terminal, platform):
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 Node.js")
    target = tmp_path / "demo"
    TemplateEngine().render_project(
        target_dir=target, package_name="demo", enable_terminal=enable_terminal
    )
    result = subprocess.run(
        [node, "-e", SCRIPT, str(target / "electron" / "main.js"), platform],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
