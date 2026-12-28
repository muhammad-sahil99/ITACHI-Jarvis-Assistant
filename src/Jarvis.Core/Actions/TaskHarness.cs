using System.Text.Json;
using System.Text.RegularExpressions;
using Jarvis.Core.Bridge;
using Jarvis.Core.Features;

namespace Jarvis.Core.Actions;

public sealed record ActionVariant(string Method, Dictionary<string, object?>? AddArgs, string Label);

/// <summary>
/// Different ways to do the same job. The harness never repeats a failed
/// method+target+arguments fingerprint; it moves down this ladder instead.
/// </summary>
public static class MethodCatalog
{
    public static IReadOnlyList<ActionVariant> Variants(PlannedAction action)
    {
        var list = new List<ActionVariant> { new(action.Method, null, "primary method") };
        switch (action.Method)
        {
            case "browser.click":
                list.Add(new("browser.dom_click", null, "DOM click in the page's isolated control world"));
                if (TryFallbackPoint(action, out double x, out double y))
                    list.Add(new("desktop.click", new Dictionary<string, object?> { ["x"] = x, ["y"] = y, ["button"] = "left", ["clicks"] = 1 }, "native desktop click at the fallback point"));
                break;
            case "browser.double_click":
                list.Add(new("browser.dom_click", null, "DOM click in the page's isolated control world"));
                if (TryFallbackPoint(action, out x, out y))
                    list.Add(new("desktop.double_click", new Dictionary<string, object?> { ["x"] = x, ["y"] = y }, "native double click at the fallback point"));
                break;
            case "browser.right_click":
                list.Add(new("browser.dom_click", null, "DOM click in the page's isolated control world"));
                break;
            case "desktop.type":
                list.Add(new("desktop.type", new Dictionary<string, object?> { ["rhythm"] = false }, "direct Unicode typing without rhythm pauses"));
                break;
            case "connector.whatsapp.send_message":
                bool draft = action.Args != null && action.Args.TryGetValue("draft_only", out var d) && d is true;
                bool viaEnter = action.Args != null && action.Args.TryGetValue("via_enter", out var e) && e is true;
                if (!draft && !viaEnter) list.Add(new(action.Method, new Dictionary<string, object?> { ["via_enter"] = true }, "press Enter instead of the Send button"));
                break;
        }
        return list;
    }

    private static bool TryFallbackPoint(PlannedAction action, out double x, out double y)
    {
        x = y = 0;
        if (action.Args == null) return false;
        if (!action.Args.TryGetValue("fallback_point", out var raw) || raw is null) return false;
        try
        {
            using var doc = JsonDocument.Parse(JsonSerializer.Serialize(raw, BridgeClient.Json));
            var root = doc.RootElement;
            if (root.ValueKind == JsonValueKind.Object && root.TryGetProperty("x", out var xe) && root.TryGetProperty("y", out var ye)
                && xe.TryGetDouble(out x) && ye.TryGetDouble(out y) && x is >= 0 and <= 1000 && y is >= 0 and <= 1000)
                return true;
        }
        catch (JsonException) { }
        return false;
    }
}

/// <summary>
/// Runs one action: policy check, execute, then an independent read-back. A
/// success is returned only when that read-back passes. Failed variants are
/// recorded and never tried again in the same action.
///
/// Feature switches (H1-H5) gate the newer trust rules:
/// H1 three-state read-back (verified / failed / unknown), H2 persisted
/// fingerprint ledger, H3 method+args risk classifier before approval,
/// H5 ask-the-user one-time code flow.
/// </summary>
public sealed class TaskHarness
{
    private static readonly HashSet<string> TwoFactorCodes = new(StringComparer.OrdinalIgnoreCase)
    {
        "two_factor_required", "two_factor", "needs_2fa", "verification_required",
    };

    private static readonly HashSet<string> ChallengeCodes = new(StringComparer.OrdinalIgnoreCase)
    {
        "challenge_required", "captcha", "captcha_required",
    };

    private readonly IActionGateway _gateway;
    private readonly IApprovalPolicy _policy;
    private readonly LeaseManager? _leases;
    private readonly IdempotencyLedger? _ledger;
    private readonly IUserPromptPolicy? _prompts;
    private readonly FeatureFlags _features;
    private readonly AsyncLocal<int> _skillDepth = new();

    public TaskHarness(IActionGateway gateway, IApprovalPolicy policy, LeaseManager? leases = null,
        IdempotencyLedger? ledger = null, IUserPromptPolicy? prompts = null, FeatureFlags? features = null)
    {
        _gateway = gateway;
        _policy = policy;
        _leases = leases;
        _ledger = ledger;
        _prompts = prompts;
        _features = features ?? new FeatureFlags();
    }

    public static string Fingerprint(string method, string target, Dictionary<string, object?>? args)
    {
        string canonical = JsonSerializer.Serialize(args ?? new Dictionary<string, object?>(), BridgeClient.Json);
        return $"{method.Trim().ToLowerInvariant()}|{(target ?? "").Trim().ToLowerInvariant()}|{canonical}";
    }

    private static Dictionary<string, object?> Merge(Dictionary<string, object?>? original, Dictionary<string, object?>? extra)
    {
        var merged = original is null ? new Dictionary<string, object?>() : new Dictionary<string, object?>(original);
        if (extra != null) foreach (var pair in extra) merged[pair.Key] = pair.Value;
        return merged;
    }

    public async Task<ActionOutcome> ExecuteAsync(PlannedAction action, string agent, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(action.Method)) return new ActionOutcome { Verified = false, BlockCode = "bad_action", Detail = "The action has no method." };
        bool h1 = _features.IsEnabled("H1");
        bool h2 = _features.IsEnabled("H2") && _ledger is not null;
        bool h3 = _features.IsEnabled("H3");
        bool h5 = _features.IsEnabled("H5") && _prompts is not null;
        bool b1 = _features.IsEnabled("B1");
        bool b7 = _features.IsEnabled("B7");
        bool e4 = _features.IsEnabled("E4");

        // E2: a saved skill replays without a model. Each step goes through this
        // same harness, so approvals, read-back and stop rules still apply.
        if (string.Equals(action.Method.Trim(), "skill.run", StringComparison.OrdinalIgnoreCase))
        {
            if (!_features.IsEnabled("E2"))
                return Blocked("skill.run", "feature_disabled", "The E2 feature switch is off. Saved skills cannot run.");
            if (_skillDepth.Value > 0)
                return Blocked("skill.run", "nested_skill", "A skill cannot call skill.run.");
            return await ExecuteSkillAsync(action, agent, ct).ConfigureAwait(false);
        }

        var attempts = new List<ActionAttempt>();
        var failed = new HashSet<string>(StringComparer.Ordinal);
        var failedMethods = new List<string>();
        var variants = new List<ActionVariant>(MethodCatalog.Variants(action));
        // E4: stored fixes are appended after the built-in methods, never in place of them.
        if (e4 && _gateway is IFixKnowledge knowledge)
        {
            try
            {
                var hints = await knowledge.FindFixesAsync(action.Method.Trim().ToLowerInvariant(), action.Target, ct).ConfigureAwait(false);
                foreach (var hint in hints ?? Array.Empty<FixRecord>())
                {
                    string fixMethod = (hint.FixMethod ?? "").Trim();
                    if (fixMethod.Length == 0 || fixMethod.Equals(action.Method.Trim(), StringComparison.OrdinalIgnoreCase)) continue;
                    if (variants.Any(v => v.Method.Equals(fixMethod, StringComparison.OrdinalIgnoreCase))) continue;
                    string label = string.IsNullOrWhiteSpace(hint.Notes) ? "stored fix that worked after a failure before" : "stored fix: " + hint.Notes;
                    variants.Add(new ActionVariant(fixMethod, null, label));
                }
            }
            catch (OperationCanceledException) { throw; }
            catch { /* fix hints are optional */ }
        }
        foreach (var variant in variants)
        {
            ct.ThrowIfCancellationRequested();
            var args = Merge(action.Args, variant.AddArgs);
            string? actionTabId = null;
            if (variant.Method.StartsWith("browser.", StringComparison.Ordinal))
            {
                actionTabId = ArgText(args, "tab_id");
                // B1: every browser action carries the worker name so one worker owns a tab at a time.
                if (b1 && ArgText(args, "worker") is null) args["worker"] = agent;
            }
            string fingerprint = Fingerprint(variant.Method, action.Target, args);
            if (!failed.Add(fingerprint)) continue; // never repeat a failed method + target + arguments
            var candidate = action.CloneWith(variant.Method, args);
            if (h3) candidate = RiskClassifier.Apply(candidate);

            if (h2)
            {
                var prior = _ledger!.Find(fingerprint);
                if (prior is not null)
                {
                    if (string.Equals(prior.State, nameof(LedgerState.Verified), StringComparison.OrdinalIgnoreCase))
                    {
                        attempts.Add(new ActionAttempt(variant.Method, fingerprint, false, true, "Already completed and verified earlier; not repeated.", "already_done", VerificationState.Verified));
                        return new ActionOutcome { Verified = true, VerifyState = VerificationState.Verified, Method = variant.Method, Detail = "Already completed and verified earlier; not repeated.", Attempts = attempts };
                    }
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, false, false, "Skipped: this exact action already failed earlier and is not retried.", "already_failed", VerificationState.Failed));
                    continue;
                }
            }

            bool approved;
            try { approved = await _policy.ApproveAsync(candidate, agent, ct).ConfigureAwait(false); }
            catch (OperationCanceledException) { throw; }
            if (!approved)
            {
                attempts.Add(new ActionAttempt(variant.Method, fingerprint, false, false, "Not approved by the user or no approval UI is open.", "not_approved", VerificationState.Failed));
                return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Method = variant.Method, Detail = $"Not approved: {variant.Method} on {action.Target}. No further method was tried.", Attempts = attempts, BlockCode = "not_approved" };
            }

            string? resource = action.Resource;
            if (string.IsNullOrWhiteSpace(resource) && b1 && actionTabId is not null) resource = "browser:" + actionTabId;
            IDisposable? lease = null;
            try
            {
                if (!string.IsNullOrWhiteSpace(resource) && _leases is not null)
                    lease = await _leases.AcquireAsync(resource!, agent, TimeSpan.FromSeconds(60), ct).ConfigureAwait(false);

                ActionResult executed;
                try { executed = await _gateway.ExecuteAsync(candidate, ct).ConfigureAwait(false); }
                catch (OperationCanceledException) { throw; }
                catch (BridgeException e) { executed = new ActionResult(false, e.Message, default, e.Code); }
                catch (Exception e) { executed = new ActionResult(false, $"{variant.Label} failed: {e.Message}", default, "exception"); }

                // A8: a global stop halts this method ladder at once; do not try another method.
                if (!executed.Ok && string.Equals(executed.Code, "stopped", StringComparison.OrdinalIgnoreCase))
                {
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, executed.Detail, "stopped", VerificationState.Failed));
                    return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Method = variant.Method, Detail = executed.Detail, Attempts = attempts, BlockCode = "stopped" };
                }

                if (h5 && !executed.Ok && IsTwoFactorCode(executed.Code))
                {
                    string? code = await AskTwoFactorAsync(candidate, executed, agent, ct).ConfigureAwait(false);
                    if (code is null)
                    {
                        executed = new ActionResult(false, "A one-time code is needed, but the user did not give one. Nothing was submitted.", executed.Data, "two_factor_not_given");
                    }
                    else
                    {
                        string? profile = ArgText(candidate.Args, "profile");
                        string? tabId = ArgText(candidate.Args, "tab_id") ?? JsonText(executed.Data, "tab_id");
                        try { executed = await _gateway.SubmitTwoFactorAsync(profile, tabId, code, ct).ConfigureAwait(false); }
                        catch (OperationCanceledException) { throw; }
                        catch (BridgeException e) { executed = new ActionResult(false, e.Message, default, e.Code); }
                        catch (Exception e) { executed = new ActionResult(false, "The one-time code could not be submitted: " + e.Message, default, "two_factor_failed"); }
                    }
                }

                // B7: a security check is a question for the user, never something JARVIS bypasses.
                if (b7 && !executed.Ok && IsChallengeCode(executed.Code))
                {
                    string? solved = _prompts is null ? null : await AskChallengeAsync(candidate, agent, ct).ConfigureAwait(false);
                    if (solved is null)
                    {
                        const string blocked = "Stopped at a security check. The user must solve it in the browser; JARVIS does not try to bypass it.";
                        attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, blocked, "challenge_required", VerificationState.Failed));
                        return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Method = variant.Method, Detail = blocked, Attempts = attempts, BlockCode = "challenge_required" };
                    }
                    try { executed = await _gateway.ExecuteAsync(candidate, ct).ConfigureAwait(false); }
                    catch (OperationCanceledException) { throw; }
                    catch (BridgeException e) { executed = new ActionResult(false, e.Message, default, e.Code); }
                    catch (Exception e) { executed = new ActionResult(false, $"{variant.Label} failed: {e.Message}", default, "exception"); }
                    if (!executed.Ok && IsChallengeCode(executed.Code))
                    {
                        const string still = "The security check is still on the page. Ask the user to finish it, then try again.";
                        attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, still, "challenge_required", VerificationState.Failed));
                        return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Method = variant.Method, Detail = still, Attempts = attempts, BlockCode = "challenge_required" };
                    }
                }
                // B7: when the site asks JARVIS to slow down, stop instead of hammering it with other methods.
                if (b7 && !executed.Ok && string.Equals(executed.Code, "rate_limited", StringComparison.OrdinalIgnoreCase))
                {
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, executed.Detail, "rate_limited", VerificationState.Failed));
                    return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Method = variant.Method, Detail = executed.Detail, Attempts = attempts, BlockCode = "rate_limited" };
                }

                if (!executed.Ok)
                {
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, executed.Detail, executed.Code, VerificationState.Failed));
                    failedMethods.Add(variant.Method);
                    if (h2) _ledger!.Record(fingerprint, variant.Method, action.Target, LedgerState.Failed, agent, executed.Detail);
                    continue; // try a genuinely different method, not this one again
                }

                VerificationResult verified;
                try { verified = await _gateway.VerifyAsync(candidate, executed, ct).ConfigureAwait(false); }
                catch (OperationCanceledException) { throw; }
                catch (BridgeException e) { verified = VerificationResult.Unknown(e.Message); }
                catch (Exception e) { verified = VerificationResult.Unknown("Read-back failed: " + e.Message); }

                VerificationState state = h1 ? verified.Outcome : (verified.Verified ? VerificationState.Verified : VerificationState.Failed);
                if (state == VerificationState.Verified)
                {
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, true, verified.Detail, null, VerificationState.Verified));
                    if (h2) _ledger!.Record(fingerprint, variant.Method, action.Target, LedgerState.Verified, agent, verified.Detail);
                    // E4: a verified method that fixed an earlier failure in this run becomes knowledge.
                    if (e4 && failedMethods.Count > 0 && _gateway is IFixKnowledge fixer
                        && !variant.Method.Equals(action.Method.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        try
                        {
                            var fix = new FixRecord("", action.Method.Trim().ToLowerInvariant(), action.Target ?? "", "", failedMethods.Distinct(StringComparer.OrdinalIgnoreCase).ToList(),
                                variant.Method.Trim().ToLowerInvariant(), $"Worked for {action.Target} after {string.Join(", ", failedMethods.Distinct(StringComparer.OrdinalIgnoreCase))}".Trim(), "", 1);
                            await fixer.RecordFixAsync(fix, ct).ConfigureAwait(false);
                        }
                        catch (OperationCanceledException) { throw; }
                        catch { /* recording a fix never changes the result */ }
                    }
                    return new ActionOutcome { Verified = true, VerifyState = VerificationState.Verified, Method = variant.Method, Detail = string.IsNullOrWhiteSpace(verified.Detail) ? executed.Detail : verified.Detail, Evidence = verified.Data, Execution = executed.Data, Attempts = attempts };
                }
                if (h1 && state == VerificationState.Unknown)
                {
                    // The action ran. Read-back could not tell us the result, so we stop
                    // instead of trying another method that could act twice.
                    string detail = "Executed, but read-back is unknown. " + verified.Detail;
                    attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, detail, "unverified", VerificationState.Unknown));
                    if (h2) _ledger!.Record(fingerprint, variant.Method, action.Target, LedgerState.Unknown, agent, detail);
                    return new ActionOutcome { Verified = false, VerifyState = VerificationState.Unknown, Method = variant.Method, Detail = detail, Evidence = verified.Data, Attempts = attempts, BlockCode = "unverified" };
                }
                attempts.Add(new ActionAttempt(variant.Method, fingerprint, true, false, $"Executed, but read-back did not confirm it. {verified.Detail}", "unverified", VerificationState.Failed));
                failedMethods.Add(variant.Method);
                if (h2) _ledger!.Record(fingerprint, variant.Method, action.Target, LedgerState.Failed, agent, verified.Detail);
                // Execution happened. If the read-back failed, do not repeat the same method; try the next variant.
            }
            finally { lease?.Dispose(); }
        }

        bool skippedOnly = attempts.Count > 0 && attempts.All(a => a.Code == "already_failed");
        if (skippedOnly)
            return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Detail = $"{action.Target}: this exact action already failed earlier and was not retried.", Attempts = attempts, BlockCode = "already_failed" };
        string summary = attempts.Count == 0
            ? $"No method is available for {action.Method} on {action.Target}."
            : $"{action.Target}: {attempts.Count} method(s) failed or could not be confirmed. Last: {attempts[^1].Detail}";
        return new ActionOutcome { Verified = false, VerifyState = VerificationState.Failed, Detail = summary, Attempts = attempts, BlockCode = "methods_exhausted" };
    }

    private static ActionOutcome Blocked(string method, string code, string detail) => new()
    {
        Verified = false, VerifyState = VerificationState.Failed, Method = method, Detail = detail, BlockCode = code,
    };

    /// <summary>E2: run each saved step through the normal ladder. No model is called.</summary>
    private async Task<ActionOutcome> ExecuteSkillAsync(PlannedAction action, string agent, CancellationToken ct)
    {
        string name = ArgText(action.Args, "name") ?? (string.IsNullOrWhiteSpace(action.Target) ? "" : action.Target.Trim());
        if (string.IsNullOrWhiteSpace(name)) return Blocked("skill.run", "bad_action", "skill.run needs args.name or a target with the skill name.");
        if (_gateway is not ISkillSource source) return Blocked("skill.run", "skill_unavailable", "This action gateway cannot read saved skills.");
        SkillRecord? skill;
        try { skill = await source.GetSkillAsync(name, ct).ConfigureAwait(false); }
        catch (OperationCanceledException) { throw; }
        catch (BridgeException e) { return Blocked("skill.run", e.Code, e.Message); }
        catch (Exception e) { return Blocked("skill.run", "skill_failed", "The saved skill could not be read: " + e.Message); }
        if (skill is null) return Blocked("skill.run", "skill_not_found", $"No saved skill named '{name}' was found.");
        if (skill.Steps.Count == 0) return Blocked("skill.run", "skill_empty", $"The saved skill '{skill.Name}' has no steps.");
        if (skill.Steps.Count > 40) return Blocked("skill.run", "skill_too_large", $"The saved skill '{skill.Name}' has more than 40 steps.");

        var attempts = new List<ActionAttempt>();
        var stepResults = new List<object?>();
        string? tabId = null;
        int index = 0;
        _skillDepth.Value++;
        try
        {
            foreach (var step in skill.Steps)
            {
                ct.ThrowIfCancellationRequested();
                index++;
                string method = (step.Method ?? "").Trim().ToLowerInvariant();
                if (method.Length == 0) return SkillStepFailed(skill, index, "(empty)", "bad_action", "The step has no method.", attempts, VerificationState.Failed);
                if (method == "skill.run") return SkillStepFailed(skill, index, method, "nested_skill", "A skill cannot call skill.run.", attempts, VerificationState.Failed);
                bool stepUsesTab = IsTabPlaceholder(step.Args);
                if (stepUsesTab && string.IsNullOrWhiteSpace(tabId))
                    return SkillStepFailed(skill, index, method, "skill_tab_missing", "This step uses $tab, but no earlier step returned a tab id.", attempts, VerificationState.Failed);
                var stepArgs = ResolveSkillArgs(step.Args, stepUsesTab ? tabId : null);
                var sub = new PlannedAction { Method = method, Target = step.Target ?? "", Args = stepArgs, Expect = step.Expect, Risk = "read" };
                // The step keeps its own risk check: the stored risk and the classifier both apply.
                var (classified, _) = RiskClassifier.ClassifyFor(method, sub.Target, sub.Args);
                string declared = (step.Risk ?? "").Trim();
                sub.Risk = declared.Length == 0 ? classified : RiskClassifier.Stricter(declared, classified);

                var outcome = await ExecuteAsync(sub, agent, ct).ConfigureAwait(false);
                foreach (var a in outcome.Attempts)
                    attempts.Add(new ActionAttempt($"step {index}: {a.Method}", a.Fingerprint, a.Executed, a.Verified, a.Detail, a.Code, a.State));
                if (!outcome.Verified)
                {
                    string code = outcome.BlockCode switch
                    {
                        "not_approved" => "skill_step_not_approved",
                        "stopped" => "stopped",
                        "already_failed" => "already_failed",
                        _ => "skill_step_failed",
                    };
                    var state = outcome.VerifyState == VerificationState.Unknown ? VerificationState.Unknown : VerificationState.Failed;
                    string failedMethod = string.IsNullOrWhiteSpace(outcome.Method) ? method : outcome.Method;
                    return SkillStepFailed(skill, index, failedMethod, code, outcome.Detail, attempts, state);
                }
                string? stepTab = JsonText(outcome.Execution, "tab_id") ?? JsonText(outcome.Evidence, "tab_id") ?? ArgText(sub.Args, "tab_id");
                if (!string.IsNullOrWhiteSpace(stepTab)) tabId = stepTab;
                stepResults.Add(new Dictionary<string, object?>
                {
                    ["step"] = index, ["method"] = outcome.Method, ["detail"] = outcome.Detail, ["tab_id"] = tabId ?? "",
                });
            }
        }
        finally { _skillDepth.Value = Math.Max(0, _skillDepth.Value - 1); }

        var evidence = JsonSerializer.SerializeToElement(new Dictionary<string, object?>
        {
            ["skill"] = skill.Name, ["skill_id"] = skill.Id, ["steps"] = stepResults, ["tab_id"] = tabId ?? "",
        }, BridgeClient.Json);
        return new ActionOutcome
        {
            Verified = true, VerifyState = VerificationState.Verified, Method = "skill.run",
            Detail = $"Skill '{skill.Name}' ran {skill.Steps.Count} step(s), each verified.", Evidence = evidence, Attempts = attempts,
        };
    }

    private static ActionOutcome SkillStepFailed(SkillRecord skill, int index, string method, string code, string detail, List<ActionAttempt> attempts, VerificationState state)
    {
        string text = $"Skill '{skill.Name}' stopped at step {index} of {skill.Steps.Count} ({method}): {detail}";
        attempts.Add(new ActionAttempt("skill.run", $"skill:{skill.Name}:{index}", true, false, text, code, state));
        return new ActionOutcome { Verified = false, VerifyState = state, Method = "skill.run", Detail = text, Attempts = attempts, BlockCode = code };
    }

    private static bool IsTabPlaceholder(Dictionary<string, object?>? args) =>
        ArgText(args, "tab_id") is { } text && text.Trim() == "$tab";

    private static Dictionary<string, object?> ResolveSkillArgs(Dictionary<string, object?>? args, string? tabId)
    {
        var clean = args is null ? new Dictionary<string, object?>() : new Dictionary<string, object?>(args);
        if (IsTabPlaceholder(clean) && !string.IsNullOrWhiteSpace(tabId)) clean["tab_id"] = tabId;
        return clean;
    }

    private static bool IsTwoFactorCode(string? code) => !string.IsNullOrWhiteSpace(code) && TwoFactorCodes.Contains(code.Trim());

    private static bool IsChallengeCode(string? code) => !string.IsNullOrWhiteSpace(code) && ChallengeCodes.Contains(code.Trim());

    private async Task<string?> AskChallengeAsync(PlannedAction candidate, string agent, CancellationToken ct)
    {
        var prompt = new UserPromptRequest(
            Guid.NewGuid().ToString("N")[..12], agent, "challenge", "Security check",
            $"Solve the security check on the page for {candidate.Method} on {candidate.Target} in the browser window, then type done and send. JARVIS does not solve or bypass it.",
            candidate.Target ?? "");
        string? answer = await _prompts!.AskAsync(prompt, ct).ConfigureAwait(false);
        return string.IsNullOrWhiteSpace(answer) ? null : answer.Trim();
    }

    private async Task<string?> AskTwoFactorAsync(PlannedAction candidate, ActionResult executed, string agent, CancellationToken ct)
    {
        var prompt = new UserPromptRequest(
            Guid.NewGuid().ToString("N")[..12], agent, "two_factor", "One-time code needed",
            $"Enter the one-time code for {candidate.Method} on {candidate.Target}. The code goes only to the page. JARVIS does not save it and does not give it to the model.",
            candidate.Target ?? "");
        string? answer = await _prompts!.AskAsync(prompt, ct).ConfigureAwait(false);
        if (string.IsNullOrWhiteSpace(answer)) return null;
        string code = answer.Trim();
        if (code.Length is < 4 or > 32 || code.Any(char.IsControl)) return null;
        return code;
    }

    private static string? ArgText(Dictionary<string, object?>? args, string key)
    {
        if (args is null || !args.TryGetValue(key, out var value) || value is null) return null;
        if (value is string s) return string.IsNullOrWhiteSpace(s) ? null : s;
        if (value is JsonElement e && e.ValueKind == JsonValueKind.String) return e.GetString();
        return value.ToString();
    }

    private static string? JsonText(JsonElement data, string name)
    {
        if (data.ValueKind != JsonValueKind.Object || !data.TryGetProperty(name, out var value) || value.ValueKind != JsonValueKind.String) return null;
        return value.GetString();
    }
}
