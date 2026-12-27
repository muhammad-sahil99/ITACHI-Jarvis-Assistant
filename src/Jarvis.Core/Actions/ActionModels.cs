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
