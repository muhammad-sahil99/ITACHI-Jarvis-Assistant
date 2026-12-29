using System.Text.Json;
using Jarvis.Core.Bridge;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Actions;

/// <summary>
/// Executes actions through the Python sidecar, plus local memory actions.
/// Execution and verification are separate calls on purpose.
/// </summary>
public sealed class BridgeActionGateway : IActionGateway, ISkillSource, IFixKnowledge
{
    private readonly BridgeClient _bridge;
    private readonly MemoryStore? _memory;

    public BridgeActionGateway(BridgeClient bridge, MemoryStore? memory = null)
    {
        _bridge = bridge;
        _memory = memory;
    }

    private static string Detail(JsonElement data, string fallback)
    {
        if (data.ValueKind == JsonValueKind.Object)
        {
            if (data.TryGetProperty("detail", out var d) && d.ValueKind == JsonValueKind.String) return d.GetString() ?? fallback;
            if (data.TryGetProperty("note", out var n) && n.ValueKind == JsonValueKind.String) return n.GetString() ?? fallback;
        }
        return fallback;
    }

    private static bool IsOk(JsonElement data) => !(data.ValueKind == JsonValueKind.Object && data.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.False);

    public async Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default)
    {
        string method = action.Method.Trim().ToLowerInvariant();
        var args = action.Args ?? new Dictionary<string, object?>();
        if (method.StartsWith("memory.", StringComparison.Ordinal))
            return await ExecuteMemoryAsync(method, args, ct).ConfigureAwait(false);
        try
        {
            if (method == "skill.record")
            {
                var data = await _bridge.CallAsync("skills.record", SkillRecordArgs(args, "agent"), TimeSpan.FromSeconds(30), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                string saved = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("skill", out var sk) && sk.ValueKind == JsonValueKind.Object && sk.TryGetProperty("name", out var nm) && nm.ValueKind == JsonValueKind.String ? nm.GetString() ?? "" : "";
                return new ActionResult(ok, ok ? $"Saved skill '{saved}'." : "The skill was not saved.", data, ok ? null : "skill_failed");
            }
            if (method == "skill.list")
            {
                var data = await _bridge.CallAsync("skills.list", null, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
                int count = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("skills", out var list) && list.ValueKind == JsonValueKind.Array ? list.GetArrayLength() : 0;
                return new ActionResult(IsOk(data), $"{count} saved skill(s).", data, IsOk(data) ? null : "skill_failed");
            }
            if (method.StartsWith("connector.", StringComparison.Ordinal))
            {
                string[] parts = method.Split('.', 3);
                if (parts.Length < 3 || parts[1].Length == 0 || parts[2].Length == 0)
                    return new ActionResult(false, "Connector actions look like connector.<id>.<action>.", default, "bad_action");
                var data = await _bridge.CallAsync("connectors.act", new Dictionary<string, object?> { ["connector_id"] = parts[1], ["action"] = parts[2], ["args"] = args }, TimeSpan.FromSeconds(240), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                return new ActionResult(ok, Detail(data, ok ? $"{parts[1]} {parts[2]} completed. Waiting for read-back." : $"{parts[1]} {parts[2]} did not complete."), data, ok ? null : "connector_failed");
            }
            if (method == "hardware.status")
            {
                // I2: hardware data route to Chef. The sidecar reads real sources; missing ones are reported.
                var data = await _bridge.CallAsync("hardware.status", null, TimeSpan.FromSeconds(30), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                return new ActionResult(ok, ok ? "Hardware readings collected." : "Hardware readings could not be collected.", data, ok ? null : "hardware_failed");
            }
            if (method == "ui.open" || method == "holo.show")
            {
                // F3/F4: the sidecar checks the payload and the switch; the desktop app draws the panel.
                var data = await _bridge.CallAsync(method, args, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                string detail = method == "ui.open"
                    ? (ok ? $"Opened the {Str(data, "title")} panel." : "The panel was not opened.")
                    : (ok ? "The explanation window was sent to the desktop app." : "The explanation window was not opened.");
                return new ActionResult(ok, detail, data, ok ? null : "action_failed");
            }
            if (method == "ai.vision")
            {
                var data = await _bridge.CallAsync("ai.vision", args, TimeSpan.FromSeconds(180), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                string content = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("content", out var c) && c.ValueKind == JsonValueKind.String ? c.GetString() ?? "" : "";
                bool answered = ok && content.Length > 0;
                return new ActionResult(answered, answered ? "Vision model answered." : "Vision model returned no answer.", data, answered ? null : "vision_failed");
            }
            if (method.StartsWith("browser.", StringComparison.Ordinal) || method.StartsWith("desktop.", StringComparison.Ordinal)
                || method.StartsWith("terminal.", StringComparison.Ordinal) || method.StartsWith("file.", StringComparison.Ordinal)
                || method.StartsWith("office.", StringComparison.Ordinal) || method.StartsWith("web.", StringComparison.Ordinal))
            {
                var data = await _bridge.CallAsync("automation.execute", new Dictionary<string, object?> { ["method"] = method, ["args"] = args }, TimeSpan.FromSeconds(240), ct).ConfigureAwait(false);
                bool ok = IsOk(data);
                return new ActionResult(ok, Detail(data, ok ? $"{method} completed. Waiting for read-back." : $"{method} did not complete."), data, ok ? null : "action_failed");
            }
        }
        catch (BridgeException e)
        {
            return new ActionResult(false, e.Message, default, e.Code);
        }
        return new ActionResult(false, $"Unknown action method '{action.Method}'. Use browser.*, desktop.*, terminal.*, file.*, office.*, web.*, connector.<id>.<action>, memory.* or skill.*.", default, "unknown_method");
    }

    public async Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default)
    {
        string method = action.Method.Trim().ToLowerInvariant();
        var args = action.Args ?? new Dictionary<string, object?>();
        if (method.StartsWith("memory.", StringComparison.Ordinal))
            return await VerifyMemoryAsync(method, args, execution, ct).ConfigureAwait(false);
        try
        {
            if (method == "skill.record")
            {
                string name = args.TryGetValue("name", out var n) && n is not null ? n.ToString() ?? "" : "";
                if (string.IsNullOrWhiteSpace(name)) return VerificationResult.FailedResult("The skill has no name to read back.");
                try
                {
                    var data = await _bridge.CallAsync("skills.get", new Dictionary<string, object?> { ["name"] = name }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
                    var skill = ParseSkill(data);
                    var wanted = SkillStepsArg(args);
                    bool ok = skill is not null && skill.Steps.Count == wanted.Count
                        && skill.Steps.Select((s, i) => s.Method.Equals(wanted[i].Method, StringComparison.OrdinalIgnoreCase)).All(match => match);
                    return new VerificationResult(ok, ok ? "The skill was read back with the saved steps." : "The skill was not found on read-back or its steps differ.", data);
                }
                catch (BridgeException e) when (e.Code == "not_found")
                {
                    return VerificationResult.FailedResult("The skill was not found on read-back.");
                }
            }
            if (method == "skill.list")
            {
                bool ok = execution.Ok && execution.Data.ValueKind == JsonValueKind.Object && execution.Data.TryGetProperty("skills", out var skills) && skills.ValueKind == JsonValueKind.Array;
                return new VerificationResult(ok, ok ? "The skills list was read back from the store." : "No skills list was returned.", execution.Data);
            }
            if (method.StartsWith("connector.", StringComparison.Ordinal))
            {
                string[] parts = method.Split('.', 3);
                if (parts.Length < 3) return VerificationResult.FailedResult("Bad connector action.");
                var data = await _bridge.CallAsync("connectors.verify", new Dictionary<string, object?> { ["connector_id"] = parts[1], ["action"] = parts[2], ["args"] = args, ["evidence"] = execution.Data }, TimeSpan.FromSeconds(120), ct).ConfigureAwait(false);
                bool verified = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("verified", out var v) && v.ValueKind == JsonValueKind.True;
                bool unverifiable = data.ValueKind == JsonValueKind.Object && ((data.TryGetProperty("unverifiable", out var u) && u.ValueKind == JsonValueKind.True) || (data.TryGetProperty("raw", out var raw) && raw.ValueKind == JsonValueKind.Object && raw.TryGetProperty("unverifiable", out var ru) && ru.ValueKind == JsonValueKind.True));
                VerificationState state = unverifiable || StateText(data) == "unknown" ? VerificationState.Unknown : (verified ? VerificationState.Verified : VerificationState.Failed);
                return new VerificationResult(verified, Detail(data, verified ? "Read-back confirmed the result." : "Read-back did not confirm the result."), data, state);
            }
            if (method == "hardware.status")
            {
                // I1/I2: read the machine again and confirm the same platform and a good snapshot.
                if (!execution.Ok) return VerificationResult.FailedResult("Hardware readings were not collected.");
                var data = await _bridge.CallAsync("hardware.status", null, TimeSpan.FromSeconds(30), ct).ConfigureAwait(false);
                bool ok = IsOk(data) && data.ValueKind == JsonValueKind.Object && data.TryGetProperty("ok", out var flag) && flag.ValueKind == JsonValueKind.True
                    && Str(data, "platform") == Str(execution.Data, "platform");
                return new VerificationResult(ok, ok ? "Hardware readings were read back from the sidecar." : "The second hardware read did not match.", data);
            }
            if (method == "ui.open")
            {
                // F4: read the real view list back and confirm the opened view is one of them.
                if (!execution.Ok) return VerificationResult.FailedResult("The panel was not opened.");
                var data = await _bridge.CallAsync("ui.views", null, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
                string view = Str(execution.Data, "view");
                bool found = view.Length > 0 && data.ValueKind == JsonValueKind.Object && data.TryGetProperty("views", out var list) && list.ValueKind == JsonValueKind.Array
                    && list.EnumerateArray().Any(v => Str(v, "id").Equals(view, StringComparison.OrdinalIgnoreCase));
                return new VerificationResult(found, found ? $"The {view} panel is in the Control Center list." : "The opened view was not found on read-back.", data);
            }
            if (method == "holo.show")
            {
                // F3: read the kept panels back and confirm the same panel id and title exist.
                if (!execution.Ok) return VerificationResult.FailedResult("The explanation window was not sent.");
                var data = await _bridge.CallAsync("holo.list", null, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
                string id = execution.Data.ValueKind == JsonValueKind.Object && execution.Data.TryGetProperty("panel", out var panel) ? Str(panel, "id") : "";
                string title = execution.Data.ValueKind == JsonValueKind.Object && execution.Data.TryGetProperty("panel", out var panel2) ? Str(panel2, "title") : "";
                bool found = id.Length > 0 && data.ValueKind == JsonValueKind.Object && data.TryGetProperty("panels", out var panels) && panels.ValueKind == JsonValueKind.Array
                    && panels.EnumerateArray().Any(p => Str(p, "id") == id && Str(p, "title") == title);
                return new VerificationResult(found, found ? "The explanation panel was read back from the panel store." : "The explanation panel was not found on read-back.", data);
            }
            if (method == "ai.vision")
            {
                bool answered = execution.Ok && execution.Data.ValueKind == JsonValueKind.Object && execution.Data.TryGetProperty("content", out var vc) && vc.ValueKind == JsonValueKind.String && (vc.GetString()?.Length ?? 0) > 0;
                return answered ? new VerificationResult(true, "Read-only vision answer received.", execution.Data) : VerificationResult.FailedResult("The vision model did not return an answer.");
            }
            if (method.StartsWith("browser.", StringComparison.Ordinal))
            {
                if (method == "browser.parallel")
                    return VerificationResult.Unknown("Parallel browser batches are not auto-verified. Use one verified action per tab or add explicit checks.");
                string? tabId = null;
                if (args.TryGetValue("tab_id", out var t) && t is not null) tabId = t.ToString();
                if (execution.Data.ValueKind == JsonValueKind.Object && execution.Data.TryGetProperty("tab_id", out var rt) && rt.ValueKind == JsonValueKind.String && rt.GetString() is { Length: > 0 } fromResult)
                    tabId = fromResult;
                var verifyArgs = new Dictionary<string, object?>();
                if (args.TryGetValue("profile", out var profile) && profile is not null) verifyArgs["profile"] = profile;
                if (!string.IsNullOrWhiteSpace(tabId)) verifyArgs["tab_id"] = tabId;
                verifyArgs["expect"] = action.Expect ?? new Dictionary<string, object?>();
                var data = await _bridge.CallAsync("automation.verify", new Dictionary<string, object?> { ["method"] = "browser", ["args"] = verifyArgs }, TimeSpan.FromSeconds(90), ct).ConfigureAwait(false);
                bool verified = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("verified", out var v) && v.ValueKind == JsonValueKind.True;
                string detail = "Page read-back confirmed the expected state.";
                if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("checks", out var checks) && checks.ValueKind == JsonValueKind.Array)
                {
                    var failed = checks.EnumerateArray().Where(c => !(c.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True)).Select(c => c.TryGetProperty("name", out var n) ? n.GetString() : "check").ToList();
                    if (failed.Count > 0) detail = "Page read-back failed: " + string.Join(", ", failed) + ".";
                }
                VerificationState state = verified ? VerificationState.Verified : (StateText(data) == "unknown" ? VerificationState.Unknown : VerificationState.Failed);
                return new VerificationResult(verified, detail, data, state);
            }
            if (method.StartsWith("desktop.", StringComparison.Ordinal))
            {
                var verifyArgs = new Dictionary<string, object?> { ["expect"] = action.Expect ?? new Dictionary<string, object?>() };
                var data = await _bridge.CallAsync("automation.verify", new Dictionary<string, object?> { ["method"] = "desktop", ["args"] = verifyArgs }, TimeSpan.FromSeconds(60), ct).ConfigureAwait(false);
                bool verified = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("verified", out var v) && v.ValueKind == JsonValueKind.True;
                VerificationState state = verified ? VerificationState.Verified : (StateText(data) == "unknown" ? VerificationState.Unknown : VerificationState.Failed);
                return new VerificationResult(verified, verified ? "Desktop read-back confirmed the expected window state." : "Desktop read-back did not confirm the expected window state. Add expect.title_contains for a real check.", data, state);
            }
            if (method.StartsWith("terminal.", StringComparison.Ordinal) || method.StartsWith("file.", StringComparison.Ordinal) || method.StartsWith("office.", StringComparison.Ordinal)
                || method.StartsWith("web.", StringComparison.Ordinal))
            {
                string prefix = method.Split('.', 2)[0];
                var verifyArgs = new Dictionary<string, object?>
                {
                    ["method"] = method,
                    ["call_args"] = args,
                    ["expect"] = action.Expect ?? new Dictionary<string, object?>(),
                    ["evidence"] = execution.Data,
                };
                var data = await _bridge.CallAsync("automation.verify", new Dictionary<string, object?> { ["method"] = prefix, ["args"] = verifyArgs }, TimeSpan.FromSeconds(180), ct).ConfigureAwait(false);
                bool verified = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("verified", out var v) && v.ValueKind == JsonValueKind.True;
                string detail = verified ? "Read-back confirmed the result." : "Read-back did not confirm the result.";
                if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("checks", out var checks) && checks.ValueKind == JsonValueKind.Array)
                {
                    var failed = checks.EnumerateArray().Where(c => !(c.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True)).Select(c => c.TryGetProperty("name", out var n) ? n.GetString() : "check").ToList();
                    if (failed.Count > 0) detail = "Read-back failed: " + string.Join(", ", failed) + ".";
                }
                VerificationState localState = verified ? VerificationState.Verified : (StateText(data) == "unknown" ? VerificationState.Unknown : VerificationState.Failed);
                return new VerificationResult(verified, detail, data, localState);
            }
        }
        catch (BridgeException e)
        {
            return VerificationResult.Unknown(e.Message);
        }
        catch (TimeoutException e)
        {
            return VerificationResult.Unknown(e.Message);
        }
        return VerificationResult.Unknown($"Nothing can verify '{action.Method}'.");
    }

    private static string StateText(JsonElement data) =>
        data.ValueKind == JsonValueKind.Object && data.TryGetProperty("state", out var s) && s.ValueKind == JsonValueKind.String ? (s.GetString() ?? "").ToLowerInvariant() : "";

    public async Task<ActionResult> SubmitTwoFactorAsync(string? profile, string? tabId, string code, CancellationToken ct = default)
    {
        try
        {
            var args = new Dictionary<string, object?> { ["code"] = code };
            if (!string.IsNullOrWhiteSpace(profile)) args["profile"] = profile;
            if (!string.IsNullOrWhiteSpace(tabId)) args["tab_id"] = tabId;
            var data = await _bridge.CallAsync("automation.two_factor", args, TimeSpan.FromSeconds(90), ct).ConfigureAwait(false);
            bool ok = IsOk(data);
            return new ActionResult(ok, Detail(data, ok ? "The one-time code was submitted to the page." : "The one-time code was not submitted."), data, ok ? null : "two_factor_failed");
        }
        catch (BridgeException e)
        {
            return new ActionResult(false, e.Message, default, e.Code);
        }
    }

    private static string ScopeOf(Dictionary<string, object?> args) => args.TryGetValue("namespace", out var ns) && ns is not null ? ns.ToString()! : "shared";

    private async Task<ActionResult> ExecuteMemoryAsync(string method, Dictionary<string, object?> args, CancellationToken ct)
    {
        if (_memory is null) return new ActionResult(false, "Memory is not attached to this action gateway.", default, "no_memory");
        try
        {
            if (method == "memory.remember")
            {
                string ns = ScopeOf(args);
                string key = args.TryGetValue("key", out var k) ? k?.ToString() ?? "" : "";
                string content = args.TryGetValue("content", out var c) ? c?.ToString() ?? "" : "";
                string tags = args.TryGetValue("tags", out var t) ? t?.ToString() ?? "" : "";
                double importance = 0.5;
                if (args.TryGetValue("importance", out var imp) && imp is not null) double.TryParse(imp.ToString(), System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out importance);
                var stored = await _memory.RememberAsync(ns, key, content, tags, importance, "agent", ct).ConfigureAwait(false);
                var evidence = JsonSerializer.SerializeToElement(new { ns, key, content = stored.Content });
                return new ActionResult(true, $"Remembered '{key}' in {ns}.", evidence);
            }
            if (method == "memory.forget")
            {
                string ns = ScopeOf(args);
                string key = args.TryGetValue("key", out var k) ? k?.ToString() ?? "" : "";
                bool removed = await _memory.ForgetAsync(ns, key, ct).ConfigureAwait(false);
                var evidence = JsonSerializer.SerializeToElement(new { ns, key, removed });
                return new ActionResult(true, removed ? $"Forgot '{key}' in {ns}." : $"No memory '{key}' existed in {ns}.", evidence);
            }
        }
        catch (Exception e) when (e is not OperationCanceledException)
        {
            return new ActionResult(false, e.Message, default, "memory_failed");
        }
        return new ActionResult(false, $"Unknown memory action '{method}'.", default, "unknown_method");
    }

    private async Task<VerificationResult> VerifyMemoryAsync(string method, Dictionary<string, object?> args, ActionResult execution, CancellationToken ct)
    {
        if (_memory is null) return new VerificationResult(false, "Memory is not attached.");
        string ns = ScopeOf(args);
        string key = args.TryGetValue("key", out var k) ? k?.ToString() ?? "" : "";
        var stored = await _memory.GetAsync(ns, key, ct).ConfigureAwait(false);
        if (method == "memory.remember")
        {
            string content = args.TryGetValue("content", out var c) ? (c?.ToString() ?? "").Trim() : "";
            bool ok = stored is not null && stored.Content == (content.Length > 20000 ? content[..20000] : content);
            return new VerificationResult(ok, ok ? "Memory was read back from the database." : "Memory was not found on read-back.");
        }
        if (method == "memory.forget")
        {
            bool ok = stored is null;
            return new VerificationResult(ok, ok ? "Memory is gone on read-back." : "Memory still exists on read-back.");
        }
        return new VerificationResult(false, "No read-back for this memory action.");
    }

    // ---------- E2/E3 skills ----------
    private static string Str(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";

    private static Dictionary<string, object?>? SubObject(JsonElement parent, string key) =>
        parent.ValueKind == JsonValueKind.Object && parent.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.Object
            ? JsonSerializer.Deserialize<Dictionary<string, object?>>(v.GetRawText(), BridgeClient.Json) : null;

    private static List<SkillStep> SkillStepsArg(Dictionary<string, object?> args)
    {
        var list = new List<SkillStep>();
        if (!args.TryGetValue("steps", out var raw) || raw is null) return list;
        try
        {
            var el = raw is JsonElement je ? je : JsonSerializer.SerializeToElement(raw, BridgeClient.Json);
            if (el.ValueKind != JsonValueKind.Array) return list;
            foreach (var st in el.EnumerateArray())
            {
                if (st.ValueKind != JsonValueKind.Object) continue;
                list.Add(new SkillStep(Str(st, "method"), Str(st, "target"), SubObject(st, "args"), SubObject(st, "expect"), Str(st, "risk")));
            }
        }
        catch (JsonException) { }
        return list;
    }

    private static Dictionary<string, object?> SkillRecordArgs(Dictionary<string, object?> args, string source)
    {
        var payload = new Dictionary<string, object?>
        {
            ["name"] = args.TryGetValue("name", out var n) && n is not null ? n.ToString() : "",
            ["steps"] = args.TryGetValue("steps", out var s) ? s : new List<object?>(),
            ["overwrite"] = args.TryGetValue("overwrite", out var o) && o is not null && o.ToString()!.Equals("true", StringComparison.OrdinalIgnoreCase),
            ["source"] = source,
        };
        if (args.TryGetValue("site", out var site) && site is not null) payload["site"] = site.ToString();
        if (args.TryGetValue("goal", out var goal) && goal is not null) payload["goal"] = goal.ToString();
        return payload;
    }

    private static SkillRecord? ParseSkillObject(JsonElement s)
    {
        if (s.ValueKind != JsonValueKind.Object) return null;
        var steps = new List<SkillStep>();
        if (s.TryGetProperty("steps", out var arr) && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (var st in arr.EnumerateArray())
            {
                if (st.ValueKind != JsonValueKind.Object) continue;
                steps.Add(new SkillStep(Str(st, "method"), Str(st, "target"), SubObject(st, "args"), SubObject(st, "expect"), Str(st, "risk")));
            }
        }
        return new SkillRecord(Str(s, "id"), Str(s, "name"), Str(s, "site"), Str(s, "goal"), Str(s, "source"), steps);
    }

    public static SkillRecord? ParseSkill(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object || !data.TryGetProperty("skill", out var s)) return null;
        return ParseSkillObject(s);
    }

    public async Task<SkillRecord?> GetSkillAsync(string nameOrId, CancellationToken ct = default)
    {
        try
        {
            var data = await _bridge.CallAsync("skills.get", new Dictionary<string, object?> { ["name"] = nameOrId }, TimeSpan.FromSeconds(30), ct).ConfigureAwait(false);
            return ParseSkill(data);
        }
        catch (BridgeException e) when (e.Code == "not_found") { return null; }
    }

    public async Task<IReadOnlyList<SkillRecord>> ListSkillsAsync(CancellationToken ct = default)
    {
        var data = await _bridge.CallAsync("skills.list", null, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        var list = new List<SkillRecord>();
        if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("skills", out var skills) && skills.ValueKind == JsonValueKind.Array)
            foreach (var item in skills.EnumerateArray())
                if (ParseSkillObject(item) is { } skill) list.Add(skill);
        return list;
    }

    public async Task<ActionResult> RecordSkillAsync(SkillRecord skill, CancellationToken ct = default)
    {
        try
        {
            var steps = skill.Steps.Select(st => new Dictionary<string, object?>
            {
                ["method"] = st.Method, ["target"] = st.Target ?? "", ["args"] = st.Args ?? new Dictionary<string, object?>(),
                ["expect"] = st.Expect ?? new Dictionary<string, object?>(), ["risk"] = st.Risk ?? "",
            }).ToList();
            var payload = new Dictionary<string, object?>
            {
                ["name"] = skill.Name, ["steps"] = steps, ["site"] = skill.Site ?? "", ["goal"] = skill.Goal ?? "",
                ["source"] = string.IsNullOrWhiteSpace(skill.Source) ? "agent" : skill.Source, ["overwrite"] = false,
            };
            var data = await _bridge.CallAsync("skills.record", payload, TimeSpan.FromSeconds(30), ct).ConfigureAwait(false);
            bool ok = IsOk(data);
            return new ActionResult(ok, ok ? $"Saved skill '{skill.Name}'." : "The skill was not saved.", data, ok ? null : "skill_failed");
        }
        catch (BridgeException e) { return new ActionResult(false, e.Message, default, e.Code); }
    }

    // ---------- E4 fix knowledge ----------
    public async Task<IReadOnlyList<FixRecord>> FindFixesAsync(string method, string? target, CancellationToken ct = default)
    {
        var args = new Dictionary<string, object?> { ["method"] = method };
        if (!string.IsNullOrWhiteSpace(target)) args["target"] = target;
        var data = await _bridge.CallAsync("fixes.find", args, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        var list = new List<FixRecord>();
        if (data.ValueKind != JsonValueKind.Object || !data.TryGetProperty("fixes", out var fixes) || fixes.ValueKind != JsonValueKind.Array) return list;
        foreach (var f in fixes.EnumerateArray())
        {
            if (f.ValueKind != JsonValueKind.Object) continue;
            var failed = new List<string>();
            if (f.TryGetProperty("failed_methods", out var fm) && fm.ValueKind == JsonValueKind.Array)
                foreach (var item in fm.EnumerateArray()) if (item.ValueKind == JsonValueKind.String) failed.Add(item.GetString() ?? "");
            int count = f.TryGetProperty("success_count", out var sc) && sc.TryGetInt32(out var n) ? n : 1;
            list.Add(new FixRecord(Str(f, "id"), Str(f, "method"), Str(f, "target"), Str(f, "target_key"), failed, Str(f, "fix_method"), Str(f, "notes"), Str(f, "details"), count));
        }
        return list;
    }

    public async Task RecordFixAsync(FixRecord fix, CancellationToken ct = default)
    {
        var payload = new Dictionary<string, object?>
        {
            ["method"] = fix.Method, ["target"] = fix.Target ?? "", ["failed_methods"] = fix.FailedMethods ?? new List<string>(),
            ["fix_method"] = fix.FixMethod, ["notes"] = fix.Notes ?? "", ["details"] = fix.Details ?? "",
        };
        await _bridge.CallAsync("fixes.record", payload, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
    }
}
