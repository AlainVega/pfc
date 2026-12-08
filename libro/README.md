# Compilación del libro y del resumen

Instalá una distribución TeX Live que incluya la clase LNCS (`llncs.cls`), el soporte de español, TikZ, BibLaTeX, Biber y latexmk. Desde este directorio, ejecutá:

```bash
latexmk -pdf main.tex
latexmk -pdf resumen-libro.tex
```

Cada documento usa la misma bibliografía. Latexmk ejecuta Biber y repite LaTeX hasta resolver las citas y las referencias cruzadas.
