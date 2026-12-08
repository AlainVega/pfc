"""Genera un subconjunto revisado o actualiza la cobertura de un GTFS base."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from shutil import copy2

from seleccion_cabeceras import GEOJSON_PATH, analizar_rutas
from geometria_recorridos import CABECERAS_PATH
from combinar_gtfs import combinar, leer_tablas


def main() -> None:
    """Ejecuta el notebook de forma aislada y conserva evidencia de la selección."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--salida', type=Path, required=True)
    parser.add_argument('--base', type=Path, help='Conserva cobertura e identificadores de este ZIP')
    args = parser.parse_args()
    out = args.salida.resolve()
    out.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).resolve().parent
    base = args.base.resolve() if args.base else None
    base_routes = {r['route_id'] for r in leer_tablas(base)['routes.txt']} if base else set()
    analysis = analizar_rutas()
    selected, excluded = [], []
    for route in analysis['routes']:
        reasons = []
        if not base and not route['declared']:
            reasons.append('Sin cabecera declarada')
        if base and route['id'] not in base_routes and not route['declared']:
            reasons.append('Ausente del feed base y sin cabecera declarada')
        if route['kind'] in ('abierta', 'ambigua'):
            reasons.extend(route['warnings'])
        if not base:
            reasons.extend(w for w in route['warnings'] if 'veces en la zona' in w)
        if reasons:
            excluded.append({'route_id': route['id'], 'motivos': reasons})
        else:
            selected.append(route['id'])
    geo = json.loads(GEOJSON_PATH.read_bytes())
    geo['features'] = [f for f in geo['features'] if str(f['properties']['id']) in selected]
    (out / GEOJSON_PATH.name).write_text(json.dumps(geo, ensure_ascii=False), encoding='utf-8')
    copy2(root / 'paradas_de_colectivos.geojson', out)
    copy2(CABECERAS_PATH, out / 'cabeceras_declaradas.json')
    notebook_path = root / 'simulate_gtfs_schedule.ipynb'
    notebook = json.loads(notebook_path.read_bytes())
    manifest = {
        'tipo': 'actualizacion con cobertura del feed base' if base else 'subconjunto de simulacion',
        'base_sha256': hashlib.sha256(base.read_bytes()).hexdigest() if base else None,
        'geojson_sha256': analysis['geojson_sha256'],
        'cabeceras_sha256': analysis['cabeceras_sha256'],
        'notebook_sha256': hashlib.sha256(notebook_path.read_bytes()).hexdigest(),
        'geometria_sha256': hashlib.sha256((root / 'geometria_recorridos.py').read_bytes()).hexdigest(),
        'combinador_sha256': hashlib.sha256((root / 'combinar_gtfs.py').read_bytes()).hexdigest(),
        'paradas_sha256': hashlib.sha256((root / 'paradas_de_colectivos.geojson').read_bytes()).hexdigest(),
        'rutas_regeneradas' if base else 'rutas_incluidas': selected,
        'rutas_no_regeneradas' if base else 'rutas_excluidas': excluded,
        'advertencias': {r['id']: r['warnings'] for r in analysis['routes'] if r['id'] in selected and r['warnings']},
        'retornos_sinteticos': [r['id'] for r in analysis['routes'] if r['syntheticReturn'] and r['id'] in selected],
    }
    (out / 'seleccion.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    namespace = {}
    previous = Path.cwd()
    try:
        os.chdir(out)
        for i, cell in enumerate(notebook['cells']):
            if cell['cell_type'] == 'code':
                print(f'Ejecutando celda {i}', flush=True)
                exec(compile(''.join(cell['source']), f'notebook:cell_{i}', 'exec'), namespace)
        if base:
            result = combinar(base, out / 'gtfs16.zip', out / 'gtfs17-completo.zip')
            (out / 'resultado.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
            (out / 'gtfs16.zip').rename(out / 'rutas-regeneradas.zip')
        else:
            (out / 'gtfs16.zip').rename(out / 'gtfs17.zip')
    finally:
        os.chdir(previous)
    print(out / ('gtfs17-completo.zip' if base else 'gtfs17.zip'))


if __name__ == '__main__':
    main()
