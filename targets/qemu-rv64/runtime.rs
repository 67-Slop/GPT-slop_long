#![no_std]
#![no_main]
#![allow(dead_code, unused_variables, unused_parens)]

use core::arch::{asm, global_asm};
use core::ptr::{read_volatile, write_volatile};

global_asm!(r#"
    .section .text.entry,"ax",@progbits
    .balign 4
    .globl _start
_start:
    .option push
    .option norelax
    lla gp, __global_pointer$
    lla sp, __stack_top
    .option pop
    lla t0, __bss_start
    lla t1, __bss_end
.Lclear_bss:
    bgeu t0, t1, .Lenter
    sd zero, 0(t0)
    addi t0, t0, 8
    j .Lclear_bss
.Lenter:
    tail long_kernel_entry
"#);

#[derive(Clone, Copy)]
struct Receipt { returned: bool, written: bool, failed: bool, read: bool }

#[derive(Clone, Copy)]
enum Outcome { Written, Read, Failed, Unknown }

fn uart_line(text: &str) -> Receipt {
    // QEMU virt UART0 is a byte-spaced 16550 configured by OpenSBI.
    const TX: *mut u8 = 0x1000_0000 as *mut u8;
    const LSR: *const u8 = 0x1000_0005 as *const u8;
    for byte in text.bytes().chain([b'\r', b'\n']) {
        unsafe {
            while read_volatile(LSR) & 0x20 == 0 {
                core::hint::spin_loop();
            }
            write_volatile(TX, byte);
        }
    }
    Receipt { returned: true, written: true, failed: false, read: false }
}

fn park() -> ! {
    loop { unsafe { asm!("wfi", options(nomem, nostack)); } }
}

fn stop(_: usize, reason: &str) -> ! {
    uart_line(reason);
    park()
}

#[panic_handler]
fn panic(_: &core::panic::PanicInfo<'_>) -> ! {
    stop(0, "内核异常，本轮交付到此为止。")
}
