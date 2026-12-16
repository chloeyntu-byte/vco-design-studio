# Class-B (synthetic example)

The textbook cross-coupled LC oscillator: an NMOS pair (`MN1`, `MN2`) regenerates the loss of a centre-tapped tank
inductor; a binary-weighted switched-capacitor array tunes the frequency. The `tail` variant adds a tail-current
device biased by `VDC`.

Oscillation starts when the small-signal loop gain `gm * Rp` exceeds 1 with margin; the tank resonates at
`f0 = 1 / (2 * pi * sqrt(L * C))`, where `C` is the fixed capacitance plus the array capacitance of the current code.

Every number in this pack (device sizes, losses, the magnet recipe) is fictional and only exercises the software.
