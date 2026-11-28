#!/usr/bin/env bash
# Translate Lua 5.4.7 (~30k lines of C) to Mojo, build the interpreter, and run Lua's own
# test suite and a small benchmark against the natively compiled C interpreter.
#   scripts/lua_demo.sh [workdir]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${1:-$ROOT/build/lua-demo}"
MOJO="${MOJO:-$(command -v mojo || echo ~/.venvs/mojo/bin/mojo)}"
mkdir -p "$WORK"
[ -d "$WORK/lua" ] || git clone -q --depth 1 --branch v5.4.7 https://github.com/lua/lua.git "$WORK/lua"
cd "$ROOT"
python3 -m c2mojo "$WORK/lua" --exclude "*/onelua.c" --exclude "*/luac.c" --exclude "*/ltests.c" \
  --exclude "*/testes/*" -D LUA_USE_JUMPTABLE=0 -D LUA_USE_MACOSX -o "$WORK/out" --pkg lua | head -3
"$MOJO" build -I "$WORK/out" -o "$WORK/lua_mojo" "$WORK/out/main.mojo"
clang -O2 -w -DLUA_USE_JUMPTABLE=0 -DLUA_USE_MACOSX -D_FORTIFY_SOURCE=0 -o "$WORK/lua_c" \
  $(ls "$WORK"/lua/*.c | grep -v -e onelua -e luac.c -e ltests) -lm
cd "$WORK/lua/testes"
printf "| test | native C | translated Mojo |\n| --- | --- | --- |\n"
for t in strings math sort nextvar closure literals vararg events calls constructs errors coroutine goto utf8 tpack bitwise pm db; do
  a=$(timeout 300 "$WORK/lua_c" $t.lua 2>&1 | tail -1); b=$(timeout 300 "$WORK/lua_mojo" $t.lua 2>&1 | tail -1)
  echo "| $t.lua | $a | $b |"
done
cat > "$WORK/bench.lua" <<'LUA'
local function fib(n) if n < 2 then return n end return fib(n-1) + fib(n-2) end
local r = fib(27)
local parts = {}
for i = 1, 200000 do parts[#parts+1] = tostring(i % 97) end
local s = table.concat(parts)
local cnt = 0
for d in s:gmatch("9") do cnt = cnt + 1 end
local tbl = {}
for i = 1, 200000 do tbl[i] = (i * 7919) % 100003 end
table.sort(tbl)
print(r, #s, cnt, tbl[1], tbl[#tbl])
LUA
for b in lua_c lua_mojo; do /usr/bin/time -p "$WORK/$b" "$WORK/bench.lua" 2>&1 | grep -v -e '^user' -e '^sys' | tr '\n' ' '; echo " ($b)"; done
