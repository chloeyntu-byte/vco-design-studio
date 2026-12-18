"""Fallback glyphs in master coordinates for devices with pin geometry only."""


import math


def primitive_shapes(item, kind):
    pins = item['mpins'] if 'mpins' in item else {}

    def line(*points):
        return {'t': 'line', 'pts': list(points)}

    if kind == 'mos' and {'d', 'g', 's'} <= pins.keys():
        d, g, s = (pins[t] for t in ('d', 'g', 's'))
        mid = ((d[0] + s[0]) / 2, (d[1] + s[1]) / 2)
        channel = tuple(.7 * a + .3 * b for a, b in zip(mid, g))
        rise = ((d[0] - s[0]) * .32, (d[1] - s[1]) * .32)
        rail = tuple(.7 * a + .3 * b for a, b in zip(channel, g))

        def offset(point, sign):
            return tuple(p + sign * delta for p, delta in zip(point, rise))

        top, bottom = offset(channel, 1), offset(channel, -1)
        return [line(d, offset(mid, 1), top), line(top, bottom), line(s, offset(mid, -1), bottom),
                line(g, rail), line(offset(rail, 1), offset(rail, -1))]
    if {'p', 'n'} <= pins.keys():
        a, b = pins['p'], pins['n']
        dx, dy = b[0] - a[0], b[1] - a[1]

        def along(t, side=0):
            return (a[0] + t * dx - side * dy, a[1] + t * dy + side * dx)

        if kind == 'cap':
            return [line(a, along(.4)), line(along(.4, -.24), along(.4, .24)),
                    line(along(.6, -.24), along(.6, .24)), line(along(.6), b)]
        if kind == 'res':
            return [line(a, along(.2), *(along(.25 + k * .1, (-1) ** k * .15) for k in range(6)),
                         along(.8), b)]
        if kind == 'short':
            return [line(a, b)]
        if kind == 'ind':
            return [line(*(along(k / 24, .13 * abs(math.sin(k / 24 * 3 * math.pi)))
                           for k in range(25)))]
        middle = along(.5)
        radius = .13
        return [line(a, along(.3)), line(along(.7), b),
                {'t': 'ellipse', 'box': [middle[0] - radius, middle[1] - radius,
                                         middle[0] + radius, middle[1] + radius]}]
    return [line((-.16, -.14), (.16, .14)), line((-.16, .14), (.16, -.14))]
