// Standard-library backing for ledgers, time, and an interactive terminal.
use std::cell::{Cell, RefCell};
use std::rc::Rc;
use std::sync::OnceLock;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

type Ledger = Rc<RefCell<Vec<u64>>>;

fn new_ledger(size: u64) -> Ledger {
    let mut data = Vec::new();
    let size = usize::try_from(size).unwrap_or_else(|_| stop(0, "台账长度超出地址范围"));
    data.try_reserve_exact(size)
        .unwrap_or_else(|_| stop(0, "台账空间不足"));
    data.resize(size, 0);
    Rc::new(RefCell::new(data))
}
fn copy_ledger(data: Ledger) -> Ledger {
    Rc::new(RefCell::new(data.borrow().clone()))
}
fn get_cell(data: Ledger, at: u64) -> u64 {
    let i = usize::try_from(at).ok();
    i.and_then(|i| data.borrow().get(i).copied())
        .unwrap_or_else(|| stop(0, "读取位置超出台账范围"))
}
fn set_cell(data: Ledger, at: u64, value: u64) -> u64 {
    let mut cells = data.borrow_mut();
    let cell = usize::try_from(at)
        .ok()
        .and_then(|i| cells.get_mut(i))
        .unwrap_or_else(|| stop(0, "写入位置超出台账范围"));
    *cell = value;
    value
}
fn number_text(n: u64) -> String {
    n.to_string()
}
fn elapsed_ms() -> u64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_millis() as u64
}
fn sample(limit: u64) -> u64 {
    if limit == 0 {
        stop(0, "抽取上限必须大于零")
    }
    thread_local! {
        static STATE: Cell<u64> = Cell::new((SystemTime::now().duration_since(UNIX_EPOCH)
            .unwrap_or_default().as_nanos() as u64 ^ u64::from(std::process::id())).max(1));
    }
    STATE.with(|s| {
        let mut x = s.get();
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        s.set(x);
        x % limit
    })
}

#[cfg(target_os = "linux")]
mod terminal {
    use super::*;
    use std::io::IsTerminal;
    use std::process::{Command, Stdio};
    use std::sync::atomic::{AtomicBool, Ordering};

    #[repr(C)]
    struct PollFd {
        fd: i32,
        events: i16,
        revents: i16,
    }
    extern "C" {
        fn poll(fds: *mut PollFd, count: usize, timeout: i32) -> i32;
        fn read(fd: i32, dst: *mut std::ffi::c_void, len: usize) -> isize;
        fn signal(sig: i32, handler: usize) -> usize;
    }
    static INTERRUPTED: AtomicBool = AtomicBool::new(false);
    extern "C" fn interrupt(_: i32) {
        INTERRUPTED.store(true, Ordering::Relaxed);
    }
    struct Screen {
        settings: String,
        handlers: Vec<(i32, usize)>,
    }
    impl Drop for Screen {
        fn drop(&mut self) {
            let _ = write_bytes(b"\x1b[0m\x1b[?25h\x1b[?1049l");
            let _ = Command::new("stty").arg(&self.settings).status();
            for &(sig, previous) in &self.handlers {
                unsafe {
                    signal(sig, previous);
                }
            }
        }
    }
    thread_local! { static SCREEN: RefCell<Option<Screen>> = const { RefCell::new(None) }; }
    fn write_bytes(bytes: &[u8]) -> bool {
        let mut out = io::stdout().lock();
        out.write_all(bytes).and_then(|_| out.flush()).is_ok()
    }
    pub fn open() -> bool {
        if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
            eprintln!("需要在交互终端中运行。");
            return false;
        }
        SCREEN.with(|slot| {
            if slot.borrow().is_some() {
                return true;
            }
            let Ok(saved) = Command::new("stty")
                .arg("-g")
                .stdin(Stdio::inherit())
                .output()
            else {
                eprintln!("无法启动 stty。");
                return false;
            };
            if !saved.status.success() {
                return false;
            }
            INTERRUPTED.store(false, Ordering::Relaxed);
            let mut screen = Screen {
                settings: String::from_utf8_lossy(&saved.stdout).trim().to_owned(),
                handlers: Vec::new(),
            };
            for sig in [1, 2, 15] {
                let prev = unsafe { signal(sig, interrupt as *const () as usize) };
                if prev != usize::MAX {
                    screen.handlers.push((sig, prev));
                }
            }
            let ok = Command::new("stty")
                .args([
                    "-icanon", "-echo", "-isig", "-ixon", "min", "1", "time", "0",
                ])
                .status()
                .is_ok_and(|s| s.success());
            if !ok || !write_bytes(b"\x1b[?1049h\x1b[?25l\x1b[2J") {
                return false;
            }
            *slot.borrow_mut() = Some(screen);
            true
        })
    }
    pub fn close() {
        SCREEN.with(|s| {
            s.borrow_mut().take();
        });
    }
    pub fn frame(text: String) -> bool {
        write_bytes(text.as_bytes())
    }

    // Timeout is zero, end-of-input is four. Reserve values above 255 for cursor keys.
    fn byte(ms: u64) -> u64 {
        if INTERRUPTED.load(Ordering::Relaxed) {
            return 4;
        }
        let mut p = PollFd {
            fd: 0,
            events: 1,
            revents: 0,
        };
        let rc = unsafe { poll(&mut p, 1, ms.min(i32::MAX as u64) as i32) };
        if rc == 0 {
            return 0;
        }
        if rc < 0 || p.revents & 1 == 0 {
            return 4;
        }
        let mut b = 0u8;
        if unsafe { read(0, (&mut b as *mut u8).cast(), 1) } == 1 {
            u64::from(b)
        } else {
            4
        }
    }
    pub fn key(ms: u64) -> u64 {
        let first = byte(ms);
        if first != 27 {
            return first;
        }
        if !matches!(byte(40), 91 | 79) {
            return 27;
        }
        match byte(40) {
            65 => 256,
            66 => 257,
            67 => 258,
            68 => 259,
            _ => 27,
        }
    }
}
#[cfg(not(target_os = "linux"))]
mod terminal {
    pub fn open() -> bool {
        eprintln!("交互终端需要 Linux。");
        false
    }
    pub fn close() {}
    pub fn frame(_: String) -> bool {
        false
    }
    pub fn key(_: u64) -> u64 {
        4
    }
}
use terminal::{close as restore_host, frame as term_frame, key as term_key, open as term_open};
