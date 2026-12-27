## What a query costs the binding: a query that names its roles has only
## those read (`GuiBinding.surfaceFor`), a query that names none has the whole
## frame read, and a frame the binding reads the same as the last one
## (`GuiBinding.sameReading`) keeps its surface. Every check runs the real
## `drifting` application (still until a key, then redrawing for seconds) on
## the adapter's private Xvfb, read by real captures, through the adapter in
## process.
##
## The binding is the one stand-in, and why it is not a mock: it reads the
## real frames as a binding does (two parts of the window, `keys` and `bar`,
## from their own rows of pixels), and it also writes down which roles each
## derivation was asked for. That record is what the checks are about; the
## adapter under test is the real one.

import std/[json, os, unittest]
import demo_video_script/backend
import demo_video_script_guiassert
import ./support/restless

let bin = getEnv("DVS_BIN_DIR", "build/bin")
let tool = bin / "restless"

type Calls = ref object
  scoped: seq[seq[string]]           ## the roles of each scoped derivation
  whole: int                         ## whole-frame derivations
  ctx: GuiContext

proc dark(f: Frame; y: int): int =
  ## The dark runs along row `y`.
  var on = false
  for x in 0 ..< f.image.width:
    let d = f.luma(x, y) < 128
    if d and not on: inc result
    on = d

proc read(f: Frame; roles: seq[string]): Tree =
  ## The window's two parts, each from its own rows: `keys` (one square per
  ## key the application took) and `bar` (the moving bar, while it drifts).
  result.root = node("screen", 0, 0, float(f.image.width), float(f.image.height))
  if roles.len == 0 or "keys" in roles:
    result.add(result.root, node("keys", 0, 130, float(f.image.width), 20,
                                 %*{"count": dark(f, 140)}))
  if roles.len == 0 or "bar" in roles:
    result.add(result.root, node("bar", 0, 20, float(f.image.width), 40,
                                 %*{"count": dark(f, 40)}))

proc scopedBinding(calls: Calls; scoped = true; same: bool = false): GuiBinding =
  let base = restlessBinding("scoped", app = tool)
  result = GuiBinding(name: "scoped", roles: newJNull(), resolveChord: base.resolveChord,
                      condition: base.condition)
  result.stage = proc (ctx: GuiContext; use: string; args: JsonNode) =
    calls.ctx = ctx
    base.stage(ctx, use, args)
  result.surface = proc (ctx: GuiContext; f: Frame): Tree =
    inc calls.whole
    read(f, @[])
  if scoped:
    result.surfaceFor = proc (ctx: GuiContext; f: Frame; roles: seq[string]): Tree =
      calls.scoped.add roles
      read(f, roles)
  if same:
    # this binding reads every frame the same: only the adapter's own rule
    # (an input since the last read) makes it read again
    result.sameReading = proc (ctx: GuiContext; read, now: Frame): bool = true

proc role(r: string): JsonNode = %*{"segments": [{"role": r}]}

proc launched(calls: Calls; scoped = true; same = false): Backend =
  result = newGuiAssertBackend(scopedBinding(calls, scoped, same))
  result.stage("launch-drifting", %*{})
  result.endStage()

proc nextFrame(calls: Calls) =
  ## Returns once the window has drawn a frame other than the one it shows
  ## now (the drift after a key draws one every few milliseconds).
  let start = calls.ctx.grab()
  while calls.ctx.grab().image.pixels == start.image.pixels: discard

suite "a query reads only the roles it names":
  test "a located role and a read of it derive that role alone":
    let calls = Calls()
    let b = calls.launched()
    defer: b.close()
    let l = b.locate(role("keys"))
    check l.outcome == loOne
    check b.read(l.instance, @["count"])["count"].getInt == 0
    check calls.whole == 0
    check calls.scoped == @[@["keys"]]
    # the role nothing asked about was not read
    check b.locate(role("keys")).outcome == loOne
    check calls.scoped.len == 1

  test "a second role on the same frame adds to the first, and keeps its instances":
    let calls = Calls()
    let b = calls.launched()
    defer: b.close()
    let k = b.locate(role("keys"))
    let r = b.locate(role("bar"))
    check r.outcome == loOne
    check calls.scoped == @[@["keys"], @["keys", "bar"]]
    # the instance found under the first role is still there
    check b.read(k.instance, @["count"])["count"].getInt == 0
    check calls.whole == 0

  test "a query that names no role reads the whole frame":
    let calls = Calls()
    let b = calls.launched()
    defer: b.close()
    discard b.locate(%*{"segments": [{"focused": true}]})
    check calls.whole == 1
    check calls.scoped.len == 0
    # and the whole frame answers a role query after it without a second read
    check b.locate(role("keys")).outcome == loOne
    check calls.whole == 1
    check calls.scoped.len == 0

  test "a binding without surfaceFor reads whole frames, as before":
    let calls = Calls()
    let b = calls.launched(scoped = false)
    defer: b.close()
    check b.locate(role("keys")).outcome == loOne
    check calls.whole == 1
    check calls.scoped.len == 0

suite "a frame the binding reads the same keeps its surface":
  test "a changed frame is read again unless the binding reads it the same":
    for same in [false, true]:
      let calls = Calls()
      let b = calls.launched(same = same)
      defer: b.close()
      b.send(%*{"key": "a"})
      discard b.locate(role("bar"))       # the read after the input
      let after = calls.scoped.len
      calls.nextFrame()                   # the window drew another frame
      check b.locate(role("bar")).outcome == loOne
      checkpoint "sameReading: " & $same & ", derivations " & $calls.scoped.len
      if same: check calls.scoped.len == after
      else: check calls.scoped.len == after + 1
      check calls.whole == 0

  test "an input makes the next query read again, whatever the binding says":
    let calls = Calls()
    let b = calls.launched(same = true)
    defer: b.close()
    discard b.locate(role("keys"))
    b.send(%*{"key": "a"})
    discard b.locate(role("keys"))
    check calls.scoped.len == 2

suite "an input aimed at an instance":
  # The adapter no longer reads the window before every input: a target is
  # resolved where the input is delivered (`pointOf`), from the window as it
  # is then, read for the roles the target was found under.
  test "an input with no target reads nothing":
    let calls = Calls()
    let b = calls.launched()
    defer: b.close()
    b.send(%*{"key": "a"})
    check calls.whole == 0
    check calls.scoped.len == 0

  test "a target found after the window changed is resolved in the window as it is then":
    let calls = Calls()
    let b = calls.launched()
    defer: b.close()
    let before = b.locate(role("keys"))
    check before.outcome == loOne
    b.send(%*{"key": "a"})                # the window draws its first key
    # an instance handed out before an input is gone, as it always was: the
    # runner locates it again
    var gone = false
    try: b.send(%*{"click": {}, "targets": {"target": before.instance}})
    except BackendError as e: gone = e.kind == beNotFound
    check gone
    # the key is drawn in a frame after the input: look until it is
    var after = b.locate(role("keys"))
    var drawn = 0
    for attempt in 0 ..< 200:
      after = b.locate(role("keys"))
      if after.outcome == loOne:
        drawn = b.read(after.instance, @["count"])["count"].getInt
        if drawn == 1: break
      calls.nextFrame()
    check drawn == 1
    let derived = calls.scoped.len
    b.send(%*{"click": {}, "targets": {"target": after.instance}})
    # the click read the window at most once (again only if it drew another
    # frame meanwhile), for its target's role, and nothing else
    check calls.scoped.len <= derived + 1
    for r in calls.scoped[derived .. ^1]: check r == @["keys"]
    check calls.whole == 0
