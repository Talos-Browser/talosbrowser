"""Medicion (HIPOTESIS B-ladder, ya implementada): extraer un grupo con el camino rapido de ``ladder`` (UN evaluate)
vs la ruta por elemento (``_extract_group_cdp``), en la misma tanda y la misma pagina."""
import sys, time, statistics
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from playwright.sync_api import sync_playwright
from techo_extraccion import _listado
from talos import ladder
from talos.recipe import Field

f = Field(name="items", row_selector="li.item", item_fields=[Field(name="nom", selector=".nom"), Field(name="pre", selector=".pre")])
with sync_playwright() as p:
    br = p.chromium.launch(headless=True)
    pg = br.new_context().new_page()
    pg.set_content(_listado(1, 20))
    a = ladder._extract_group_cdp(pg, f)
    b = ladder._extract_group(pg, f)
    print("talos.ladder:", ladder.__file__)
    print("equivalentes:", a == b, len(a), len(b))
    for nombre, fn in (("por_elemento", lambda: ladder._extract_group_cdp(pg, f)),
                       ("un_evaluate", lambda: ladder._extract_group(pg, f)),
                       ("lista_por_elemento", lambda: ladder._read_selector_cdp(pg, ".nom", many=True)),
                       ("lista_un_evaluate", lambda: ladder._read_selector(pg, ".nom", many=True))):
        ts = []
        for _ in range(15):
            t = time.perf_counter(); fn(); ts.append((time.perf_counter() - t) * 1000)
        print(nombre, "mediana ms", round(statistics.median(ts), 1))
    br.close()
