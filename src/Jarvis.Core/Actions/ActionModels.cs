using System.Text.Json;
using System.Text.Json.Serialization;

namespace Jarvis.Core.Actions;

public sealed class PlannedAction
{
    public string Method { get; set; } = "";
    public string Target { get; set; } = "";
    public Dictionary<string, object?>? Args { get; set; }
    public Dictionary<string, object?>? Expect { get; set; }
    /// <summary>read | write | send | call | delete | spend | publish. Unknown risks need approval.</summary>
    public string Risk { get; set; } = "read";
    public string? Resource { get; set; }

    public PlannedAction CloneWith(string method, Dictionary<string, object?>? args) => new()
    {
        Method = method, Target = Target, Args = args, Expect = Expect, Risk = Risk, Resource = Resource,
    };
}

public sealed record ActionResult(bool Ok, string Detail, JsonElement Data = default, string? Code = null);

/// <summary>H1: verified = read-back passed; failed = read-back ran and was negative; unknown = no reliable read-back.</summary>
public enum VerificationState { Failed, Unknown, Verified }

public sealed record VerificationResult(bool Verified, string Detail, JsonElement Data = default, VerificationState? State = null)
{
    public VerificationState Outcome => State ?? (Verified ? VerificationState.Verified : VerificationState.Failed);

    public static VerificationResult Confirmed(string detail, JsonElement data = default) => new(true, detail, data, VerificationState.Verified);
    public static VerificationResult FailedResult(string detail, JsonElement data = default) => new(false, detail, data, VerificationState.Failed);
    public static VerificationResult Unknown(string detail, JsonElement data = default) => new(false, detail, data, VerificationState.Unknown);
}

public sealed record ActionAttempt(string Method, string Fingerprint, bool Executed, bool Verified, string Detail, string? Code, VerificationState State = VerificationState.Failed);

public sealed class ActionOutcome
{
    public bool Verified { get; init; }
    /// <summary>H1: three-state outcome. Verified is true only when VerifyState is Verified.</summary>
    public VerificationState VerifyState { get; init; }
    public string Method { get; init; } = "";
    public string Detail { get; init; } = "";
    public JsonElement Evidence { get; init; }
    /// <summary>Raw result of the method that completed (for example the new tab_id).</summary>
    public JsonElement Execution { get; init; }
    public List<ActionAttempt> Attempts { get; init; } = new();
    public string? BlockCode { get; init; }
    public string Summary => Verified ? $"{Method}: {Detail}" : Detail;
}

public sealed record ApprovalRequest(string Id, string Agent, string Method, string Target, string Risk, string Summary);

public interface IApprovalPolicy
{
    Task<bool> ApproveAsync(PlannedAction action, string agent, CancellationToken ct = default);
}

public interface IActionGateway
{
    Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default);
    Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default);

    /// <summary>H5: submit a one-time code the user gave directly. Not an action the model can plan.</summary>
    Task<ActionResult> SubmitTwoFactorAsync(string? profile, string? tabId, string code, CancellationToken ct = default)
        => Task.FromResult(new ActionResult(false, "This action gateway cannot submit a one-time code.", default, "two_factor_unsupported"));
}

// ---------- E2/E3 saved skills ----------
public sealed record SkillStep(string Method, string Target, Dictionary<string, object?>? Args, Dictionary<string, object?>? Expect, string Risk = "");

public sealed record SkillRecord(string Id, string Name, string Site, string Goal, string Source, IReadOnlyList<SkillStep> Steps);

/// <summary>E2: reads saved skills so the harness can replay them without a model.</summary>
public interface ISkillSource
{
    Task<SkillRecord?> GetSkillAsync(string nameOrId, CancellationToken ct = default);
    Task<IReadOnlyList<SkillRecord>> ListSkillsAsync(CancellationToken ct = default) => Task.FromResult<IReadOnlyList<SkillRecord>>(Array.Empty<SkillRecord>());
    Task<ActionResult> RecordSkillAsync(SkillRecord skill, CancellationToken ct = default) => Task.FromResult(new ActionResult(false, "This gateway cannot record skills.", default, "skill_read_only"));
}

// ---------- E4 fix knowledge ----------
public sealed record FixRecord(string Id, string Method, string Target, string TargetKey, IReadOnlyList<string> FailedMethods, string FixMethod, string Notes, string Details, int SuccessCount);

/// <summary>E4: stored failures and the method that fixed them.</summary>
public interface IFixKnowledge
{
    Task<IReadOnlyList<FixRecord>> FindFixesAsync(string method, string? target, CancellationToken ct = default);
    Task RecordFixAsync(FixRecord fix, CancellationToken ct = default);
}
