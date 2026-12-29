"""Reads the cells of an old Excel file (.xls) with nothing but the standard library.

The Taipei Exchange still publishes its bond yields in that format, and openpyxl only
opens the newer .xlsx. Text and numbers are all this reads; formats, dates and styles
are left out.

    cells(open("Curve.xls", "rb").read())  →  {(sheet, row, column): "text" or 1.919, …}
"""
import struct

END = 0xFFFFFFF0        # sector numbers from here on mean "no more"


def _workbook(b):
    """The workbook stream: an .xls is a small file system with one big file inside."""
    if b[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("not an .xls file")
    size, mini = 1 << struct.unpack_from("<H", b, 30)[0], 1 << struct.unpack_from("<H", b, 32)[0]
    dir_at = struct.unpack_from("<I", b, 48)[0]
    cutoff, minifat_at, _, difat_at, difat_n = struct.unpack_from("<5I", b, 56)

    def sector(n):
        return b[(n + 1) * size:(n + 2) * size]

    fat_at = [x for x in struct.unpack_from("<109I", b, 76) if x < END]
    while difat_n and difat_at < END:
        more = struct.unpack(f"<{size // 4}I", sector(difat_at))
        fat_at += [x for x in more[:-1] if x < END]
        difat_at, difat_n = more[-1], difat_n - 1
    fat = [x for n in fat_at for x in struct.unpack(f"<{size // 4}I", sector(n))]

    def chain(n):
        out, seen = [], set()
        while n < END and n not in seen:
            seen.add(n)
            out.append(sector(n))
            n = fat[n]
        return b"".join(out)

    files = {}
    d = chain(dir_at)
    for i in range(0, len(d), 128):
        e = d[i:i + 128]
        length = struct.unpack_from("<H", e, 64)[0]
        name = e[:max(0, length - 2)].decode("utf-16-le", "ignore")
        files["/" if e[66] == 5 else name] = struct.unpack_from("<II", e, 116)
    at, length = files.get("Workbook") or files["Book"]
    if length >= cutoff:
        return chain(at)[:length]
    small, minifat = chain(files["/"][0]), chain(minifat_at)      # files under 4 KB share sectors
    minifat, out = struct.unpack(f"<{len(minifat) // 4}I", minifat), []
    while at < END:
        out.append(small[at * mini:(at + 1) * mini])
        at = minifat[at]
    return b"".join(out)[:length]


def _packed(v):
    """A number squeezed into four bytes."""
    if v & 2:
        x = (v >> 2) - (1 << 30 if v & 0x80000000 else 0)
    else:
        x = struct.unpack("<d", struct.pack("<Q", (v & 0xFFFFFFFC) << 32))[0]
    return x / 100 if v & 1 else x


def _texts(parts):
    """The table every text cell points into; it can run over several records."""
    count, out, i, p = struct.unpack_from("<I", parts[0], 4)[0], [], 0, 8
    for _ in range(count):
        while i < len(parts) and p >= len(parts[i]):
            i, p = i + 1, 0
        if i >= len(parts):
            break
        left, flags = struct.unpack_from("<HB", parts[i], p)
        p += 3
        skip = 0
        if flags & 8:
            skip, p = skip + 4 * struct.unpack_from("<H", parts[i], p)[0], p + 2
        if flags & 4:
            skip, p = skip + struct.unpack_from("<I", parts[i], p)[0], p + 4
        text, wide = "", flags & 1
        while left:
            n = min(left, (len(parts[i]) - p) // (2 if wide else 1))
            end = p + n * (2 if wide else 1)
            text += parts[i][p:end].decode("utf-16-le" if wide else "latin-1", "ignore")
            p, left = end, left - n
            if left:                             # goes on in the next record, which says again how wide it is
                i, p = i + 1, 1
                wide = parts[i][0] & 1
        while skip:
            n = min(skip, len(parts[i]) - p)
            p, skip = p + n, skip - n
            if skip:
                i, p = i + 1, 0
        out.append(text)
    return out


def cells(b):
    w, p, records = _workbook(b), 0, []
    while p + 4 <= len(w):
        kind, n = struct.unpack_from("<HH", w, p)
        records.append((kind, w[p + 4:p + 4 + n]))
        p += 4 + n
    out, texts, sheet, i = {}, [], -1, 0
    while i < len(records):
        kind, d = records[i]
        if kind == 0x809:                        # a new part starts: 0 is the workbook itself, 1 the first sheet
            sheet += 1
        elif kind == 0xFC:
            parts = [d]
            while i + 1 < len(records) and records[i + 1][0] == 0x3C:
                i += 1
                parts.append(records[i][1])
            texts = _texts(parts)
        elif kind == 0xFD:                       # text
            r, c, _, k = struct.unpack_from("<HHHI", d)
            out[sheet, r, c] = texts[k] if k < len(texts) else ""
        elif kind == 0x203:                      # a number
            r, c, _, v = struct.unpack_from("<HHHd", d)
            out[sheet, r, c] = v
        elif kind == 0x27E:                      # a packed number
            r, c, _, v = struct.unpack_from("<HHHI", d)
            out[sheet, r, c] = _packed(v)
        elif kind == 0xBD:                       # several packed numbers in a row
            r, c = struct.unpack_from("<HH", d)
            for k in range((len(d) - 6) // 6):
                out[sheet, r, c + k] = _packed(struct.unpack_from("<I", d, 6 + 6 * k)[0])
        elif kind == 0x06 and d[12:14] != b"\xff\xff":      # a formula's result
            r, c = struct.unpack_from("<HH", d)
            out[sheet, r, c] = struct.unpack_from("<d", d, 6)[0]
        i += 1
    return out
