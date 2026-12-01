from .detector import CaptchaInfo, detect
from .engine import CaptchaEngine
from .solvers import CaptchaSolver, HumanSolver, OcrSolver, VisionSolver

__all__ = [
    "CaptchaInfo", "detect", "CaptchaEngine",
    "CaptchaSolver", "VisionSolver", "OcrSolver", "HumanSolver",
]
