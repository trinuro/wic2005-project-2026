1. Run `python3 mkylib.py ./` to convert YANG model into a YANG library.

Source: https://github.com/CZ-NIC/yangson/blob/dc1e7e05fcfb69cf5c92929c8690748cca2704e8/tools/python/mkylib.py

The Python validator uses Yangson (declared in `requirements.txt`) and imports
`ietf-inet-types` and `ietf-yang-types`. Make those standard module files available
under `.env/share/yang/modules/ietf`; the validator passes this directory to
Yangson. Missing modules cause intent validation to fail closed.

From the repository root, install the exact module revisions imported by
`teras.yang` with:

```bash
mkdir -p .env/share/yang/modules/ietf
curl -fsSL 'https://raw.githubusercontent.com/YangModels/yang/96d24d44daa1dc61760b5f352487c1bd5d90a6f1/standard/ietf/RFC/ietf-inet-types%402013-07-15.yang' \
  -o .env/share/yang/modules/ietf/ietf-inet-types@2013-07-15.yang
curl -fsSL 'https://raw.githubusercontent.com/YangModels/yang/96d24d44daa1dc61760b5f352487c1bd5d90a6f1/standard/ietf/RFC/ietf-yang-types%402013-07-15.yang' \
  -o .env/share/yang/modules/ietf/ietf-yang-types@2013-07-15.yang
```

The downloads are pinned to a repository revision so schema validation does not
silently pick up a newer YANG module revision.
