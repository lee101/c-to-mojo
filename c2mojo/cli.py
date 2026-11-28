import argparse
import glob
import os
import sys

from .driver import translate


def main(argv=None):
    ap = argparse.ArgumentParser(prog="c2mojo", description="Translate C sources to a Mojo package.")
    ap.add_argument("inputs", nargs="+", help=".c files or directories (searched recursively for .c)")
    ap.add_argument("-o", "--out", required=True, help="output directory")
    ap.add_argument("--root", help="project root (files under it are 'project' code; default: common dir)")
    ap.add_argument("--pkg", help="Mojo package name (default: root dir name)")
    ap.add_argument("-I", dest="includes", action="append", default=[], help="include directory")
    ap.add_argument("-D", dest="defines", action="append", default=[], help="preprocessor define")
    ap.add_argument("--std", default=None, help="C standard (default gnu11)")
    ap.add_argument("--exclude", action="append", default=[], help="glob of files to skip")
    ap.add_argument("--patches", help="directory of agent-made .patch files to re-apply to the output")
    ap.add_argument("--optimize-hints", action="store_true",
                    help="mark vectorisable loops with # HINT(c-to-mojo/opt:...) comments and write hints.json")
    args = ap.parse_args(argv)
    files = []
    for inp in args.inputs:
        if os.path.isdir(inp):
            files += sorted(glob.glob(os.path.join(inp, "**", "*.c"), recursive=True))
        else:
            files.append(inp)
    import fnmatch
    files = [f for f in files if not any(fnmatch.fnmatch(f, ex) for ex in args.exclude)]
    if not files:
        print("no input files", file=sys.stderr)
        return 2
    tr = translate(files, args.out, root=args.root, pkg=args.pkg, include_dirs=args.includes,
                   defines=args.defines, std=args.std, optimize_hints=args.optimize_hints)
    if args.patches:
        import subprocess
        for p in sorted(glob.glob(os.path.join(args.patches, "*.patch"))):
            r = subprocess.run(["patch", "-p1", "-s", "-N", "-d", args.out, "-i", p], capture_output=True, text=True)
            print(("applied " if r.returncode == 0 else "FAILED  ") + os.path.basename(p))
    s = tr.summary
    t = s["totals"]
    print(f"{s['package']}: {sum(t.values())} items, translated {t.get('translated', 0)}, partial {t.get('partial', 0)}, "
          f"stubbed {t.get('stubbed', 0)}  (emitted {s['emitted_pct']}%, clean {s['clean_pct']}%)")
    for r, c in s["stub_reasons"][:8]:
        print(f"  {c:4d} x {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
