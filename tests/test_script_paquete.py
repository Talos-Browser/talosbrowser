"""El paquete instala un programa con su mismo nombre: los clientes de MCP arman ``uvx ... talosbrowser mcp``."""
import re
from pathlib import Path


def test_el_paquete_trae_un_script_con_su_nombre():
    texto = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    nombre = re.search(r'^name = "([^"]+)"', texto, re.M).group(1)
    scripts = texto.split("[project.scripts]", 1)[1].split("\n[", 1)[0]
    destinos = dict(re.findall(r'^([\w-]+) = "([^"]+)"', scripts, re.M))
    assert destinos[nombre] == destinos["talos"] == "talos.cli:main"
