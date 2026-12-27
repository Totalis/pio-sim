"""Built-in example programs. Each carries its own ``; @sim`` setup header.

All but the square wave and the ping-pong are adapted from Raspberry Pi's pico-examples:
Copyright (c) 2020 Raspberry Pi (Trading) Ltd., BSD-3-Clause. See THIRD-PARTY-NOTICES.
"""

EXAMPLES = {}


def example(name, text):
    EXAMPLES[name] = text.strip("\n") + "\n"


example(
    "Blink (FIFO-controlled)",
    """
; @sim set_count=1 tx=[4]
; Toggle GPIO0. The half-period comes from the TX FIFO (try pushing other values
; while paused, or edit tx=[...] above). Each half period = x + 3 cycles.
.program blink
    pull block          ; wait for a delay value from the host
    out y, 32           ; keep it in Y
.wrap_target
    mov x, y
    set pins, 1         ; LED on
lp1:
    jmp x-- lp1         ; delay for (x + 1) cycles
    mov x, y
    set pins, 0         ; LED off
lp2:
    jmp x-- lp2
.wrap
""",
)

example(
    "Square wave (side-set)",
    """
; @sim sideset_base=0
; A 50% duty square wave on GPIO0 using side-set: one pin change per instruction,
; with the delay field stretching each phase. Period = 16 cycles.
.program squarewave
.side_set 1
    nop side 1 [7]
    nop side 0 [7]
""",
)

example(
    "WS2812 LED driver",
    """
; @sim sideset_base=0 out_count=1 shift_osr_right=false autopull=true pull_threshold=24
; @sim tx=[0xFF000000, 0x00FF0000, 0x0000FF00]
; Drives WS2812 ("NeoPixel") data on GPIO0 at 10 cycles per bit: a 1 is high for
; 7 cycles, a 0 is high for 2. Each TX word holds a 24-bit GRB colour in its top bits.
.program ws2812
.side_set 1
.define public T1 2
.define public T2 5
.define public T3 3
.wrap_target
bitloop:
    out x, 1       side 0 [T3 - 1] ; side-set still happens when the instruction stalls
    jmp !x do_zero side 1 [T1 - 1] ; branch on the bit just shifted out; positive pulse
do_one:
    jmp  bitloop   side 1 [T2 - 1] ; keep driving high for a long pulse
do_zero:
    nop            side 0 [T2 - 1] ; or drive low for a short pulse
.wrap
""",
)

example(
    "UART transmitter",
    """
; @sim out_count=1 sideset_base=0 tx=[0x55, 0x41]
; 8N1 UART TX on GPIO0 at 8 cycles per bit. Uses an *optional* side-set so most
; instructions leave the pin alone. Bytes are sent LSB first.
.program uart_tx
.side_set 1 opt
    pull       side 1 [7]   ; assert stop bit, or stall with the line idle
    set x, 7   side 0 [7]   ; preload bit counter, assert start bit for 8 cycles
bitloop:                    ; runs 8 times
    out pins, 1             ; shift 1 bit from OSR to the OUT pin
    jmp x-- bitloop   [6]   ; each loop iteration is 8 cycles
""",
)

example(
    "UART receiver",
    """
; @sim outputs_init=false autopush=true push_threshold=8
; @sim drive0=bits:0100000101:8:20
; GPIO0 is driven with a serial frame (start bit, 0x41 LSB first, stop bit) at
; 8 cycles per bit. The receiver samples mid-bit and autopushes each byte; the
; ISR shifts right so the byte lands in the top 8 bits of the RX word.
.program uart_rx_mini
    wait 0 pin 0        ; wait for the start bit
    set x, 7 [10]       ; preload bit counter, delay to the middle of bit 0
bitloop:                ; loop 8 times
    in pins, 1          ; sample data
    jmp x-- bitloop [6] ; each iteration is 8 cycles
""",
)

example(
    "SPI master (loopback)",
    """
; @sim out_count=1 sideset_base=1 shift_osr_right=false shift_isr_right=false
; @sim autopull=true pull_threshold=8 autopush=true push_threshold=8 tx=[0xA5000000, 0x3C000000] sync_bypass=0x1
; SPI mode 0, MOSI = GPIO0 (OUT), SCK = GPIO1 (side-set). IN reads from GPIO0 too,
; so MISO is effectively wired to MOSI: what you send comes back. At this speed that
; needs the input synchronizer of GPIO0 to be bypassed (try it without sync_bypass).
.program spi_cpha0
.side_set 1
    out pins, 1 side 0 [1]  ; present data while SCK is low (stalls here when idle)
    in pins, 1  side 1 [1]  ; SCK rises: sample, then loop
""",
)

example(
    "PWM",
    """
; @sim sideset_base=0 init_isr=16 tx=[2, 8, 14, 5]
; Software PWM on GPIO0. The ISR holds the period (16 counts, set via init_isr),
; and each word from the TX FIFO sets the duty. 'pull noblock' re-uses the last
; value (via X) when the FIFO is empty.
.program pwm
.side_set 1 opt
    pull noblock    side 0 ; pull duty from the FIFO if there is one, else copy X
    mov x, osr             ; keep the latest duty value in X
    mov y, isr             ; Y counts down from the period
countloop:
    jmp x!=y noset         ; set the pin high when X == Y
    jmp skip        side 1
noset:
    nop                    ; dummy cycle keeps both paths the same length
skip:
    jmp y-- countloop      ; loop until Y hits 0, then fetch a new duty
""",
)

example(
    "UART loopback (two state machines)",
    """
; @sim out_count=1 sideset_base=0 tx=[0x55, 0x41]
; @sim sm=1 program=uart_rx_mini outputs_init=false autopush=true push_threshold=8
; State machine 0 sends bytes on GPIO0, and state machine 1 receives them from the
; same pin. Choose SM1 above the cards to see its log of received words: each byte is
; in the top 8 bits. The waveform shows how it samples in the middle of each bit.
.program uart_tx
.side_set 1 opt
    pull       side 1 [7]   ; assert stop bit, or stall with the line idle
    set x, 7   side 0 [7]   ; preload bit counter, assert start bit for 8 cycles
bitloop:                    ; runs 8 times
    out pins, 1             ; shift 1 bit from OSR to the OUT pin
    jmp x-- bitloop   [6]   ; each loop iteration is 8 cycles

.program uart_rx_mini
    wait 1 pin 0            ; the line is low until the transmitter has started
.wrap_target
    wait 0 pin 0            ; wait for the start bit
    set x, 7 [10]           ; preload bit counter, delay to the middle of bit 0
bitloop:                    ; loop 8 times
    in pins, 1              ; sample data
    jmp x-- bitloop [6]     ; each iteration is 8 cycles
.wrap
""",
)

example(
    "Ping-pong (IRQ flags)",
    """
; @sim set_base=0
; @sim sm=1 program=pong set_base=1
; Two state machines take turns: each makes a pulse on its own pin, sets an IRQ flag
; for the other and waits for the answer. 'wait 1 irq' also clears the flag.
; Flags 4 to 7 are only for state machines; 0 to 3 can interrupt the processor too.
.program ping
    set pins, 1 [3]     ; a pulse of 4 cycles on GPIO0
    set pins, 0
    irq set 4           ; your turn
    wait 1 irq 5        ; until the other one is done

.program pong
    wait 1 irq 4
    set pins, 1 [7]     ; a pulse of 8 cycles on GPIO1
    set pins, 0
    irq set 5
""",
)

DEFAULT_EXAMPLE = "Blink (FIFO-controlled)"
