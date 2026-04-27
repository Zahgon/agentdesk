import base64
from io import BytesIO

from PIL import Image, ImageDraw

from .base import ImgProcessor


class GridProcessor(ImgProcessor):
    """Preprocess screenshots by placing a grid over them"""

    def __init__(self, grid_px_size: int = 100):
        """Create a grid processos

        Args:
            grid_px_size (int, optional): Size of each grid. Defaults to 100.
        """
        self.grid_px_size = grid_px_size

    def draw_coordinates(
        self, draw: ImageDraw.ImageDraw, width: int, height: int
    ) -> None:
        """Draw coordinates at each grid intersection.

        Args:
            draw (ImageDraw.Draw): The draw object used to draw on the image.
            width (int): Width of the image.
            height (int): Height of the image.
        """
        pass

    def process_path(self, img_path: str, output_path: str) -> None:
        pass

    def process_b64(self, b64_img: str) -> str:
        pass
