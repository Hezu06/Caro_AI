"""User interfaces."""
from .web_server import run_web_ui

__all__ = ["run_web_ui", "run_gui"]


def run_gui():
    from .gui_customtkinter import run_gui as launch

    return launch()
