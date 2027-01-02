"""Generate ovpn-local-proxy.ico: a green status dot in a dark ring,
matching the tray icon the GUI draws, PNG-in-ICO."""

import struct
from io import BytesIO

from PIL import Image, ImageDraw

S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# Dark rounded-square background.
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=52, fill=(24, 28, 38, 255))

# Ring + green "connected" dot, like the tray status icon.
d.ellipse([48, 48, S - 48, S - 48], outline=(90, 200, 130, 255), width=18)
d.ellipse([88, 88, S - 88, S - 88], fill=(46, 180, 90, 255))

buf = BytesIO()
img.save(buf, format="PNG")
png = buf.getvalue()

# ICO container with a single 256x256 PNG entry (0 means 256 in ICO).
ico = struct.pack("<HHH", 0, 1, 1)
ico += struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 6 + 16)
ico += png

with open("ovpn-local-proxy.ico", "wb") as f:
    f.write(ico)
print("ovpn-local-proxy.ico written,", len(ico), "bytes")
