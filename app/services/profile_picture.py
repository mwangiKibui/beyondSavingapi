import base64
from io import BytesIO

from PIL import Image, ImageOps


def profile_thumbnail(data: bytes) -> str:
    with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as source:
        if source.width * source.height > 20_000_000:
            raise ValueError("Image is too large")
        source.thumbnail((256, 256), Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(source).convert("RGBA")
        image.info.clear()
        output = BytesIO()
        image.save(output, "WEBP", quality=85)
    return "data:image/webp;base64," + base64.b64encode(output.getvalue()).decode("ascii")
