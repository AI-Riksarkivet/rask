# Contributing

See `README.md` at the repo root for the build / test loop.

## Commit style

Conventional commits — see `cliff.toml` for the changelog parsers.

## Documentation

The site is `docs/`, and `zensical.toml` holds its menu. A change to what a person sees or does brings its page, its diagram
and its pictures along, in the same commit:

| You change | You also change |
| --- | --- |
| one of rask's parts, or a service it stands on | the tables and the drawing in `README.md` § What each part does, which the site's front page includes |
| a program that runs in the cluster | `docs/architecture/index.md` § What runs in the cluster |
| a page of the console | `docs/getting-started/console.md`, and its picture with `make docs-pictures` |
| what a client of the catalog meets | `docs/getting-started/python.md`, whose code the tests run, and `docs/API.md` |
| a chart value | its `# --` line in `chart/values.yaml`, then `make chart-docs` |
| a decision | a record in `docs/adr/`, with its row in the index |

`make docs` builds the site into `site/` as CI does, and fails on a dead link or a missing picture. To read a page while you
write it: `uvx --with-requirements .github/docs-requirements.txt zensical serve`.

## Adding a UI component

The console's components come from `@ui-kit/core`: a new or changed component is made in the
`ui` repository (its `README.md` and `DESIGN.md`), and reaches
the console when `frontend/console/package.json` pins the commit that carries it.
