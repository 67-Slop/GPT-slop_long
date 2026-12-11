OUTPUT_ARCH(riscv)
ENTRY(_start)

MEMORY {
    /* QEMU virt with 128 MiB RAM. The lowest 2 MiB are for OpenSBI. */
    RAM (rwx) : ORIGIN = 0x80200000, LENGTH = 126M
}

PHDRS {
    code PT_LOAD FLAGS(5);
    data PT_LOAD FLAGS(6);
}

SECTIONS {
    .text : {
        KEEP(*(.text.entry))
        *(.text .text.*)
    } > RAM :code
    .rodata : ALIGN(16) {
        *(.srodata .srodata.* .rodata .rodata.*)
    } > RAM :code
    .data : ALIGN(4096) {
        PROVIDE(__global_pointer$ = . + 0x800);
        *(.sdata .sdata.* .data .data.* .got .got.*)
    } > RAM :data
    .bss (NOLOAD) : ALIGN(16) {
        __bss_start = .;
        *(.sbss .sbss.* .bss .bss.* COMMON)
        . = ALIGN(8);
        __bss_end = .;
    } > RAM :data
    .stack (NOLOAD) : ALIGN(16) {
        . += 16K;
        __stack_top = .;
    } > RAM :data
    /DISCARD/ : { *(.eh_frame .eh_frame_hdr .comment) }
}
ASSERT(_start == ORIGIN(RAM), "OpenSBI payload entry must be first in RAM")
