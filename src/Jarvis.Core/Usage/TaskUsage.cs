using System.Text.Json;
using Jarvis.Core.Bridge;

namespace Jarvis.Core.Usage;

/// <summary>K12: the token and cost numbers from one model call (the sidecar's ai.chat usage block).</summary>
public sealed record AiChatUsage(string Model, string ProviderId, long InputTokens, long OutputTokens, double CostUsd)
{
    /// <summary>Reads the usage of an ai.chat reply. Returns null only when the reply is not an object.</summary>
    public static AiChatUsage? Parse(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) return null;
        string model = data.TryGetProperty("model", out var m) && m.ValueKind == JsonValueKind.String ? m.GetString() ?? "" : "";
        string provider = data.TryGetProperty("provider_id", out var p) && p.ValueKind == JsonValueKind.String ? p.GetString() ?? "" : "";
        long input = 0, output = 0;
        double cost = 0;
        if (data.TryGetProperty("usage", out var usage) && usage.ValueKind == JsonValueKind.Object)
        {
            input = Number(usage, "input_tokens");
            output = Number(usage, "output_tokens");
            if (usage.TryGetProperty("cost_usd", out var c) && c.ValueKind == JsonValueKind.Number && c.TryGetDouble(out double value) && value > 0) cost = value;
        }
        return new AiChatUsage(model, provider, input, output, cost);
    }

    private static long Number(JsonElement usage, string name)
        => usage.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.Number && value.TryGetInt64(out long number) && number > 0 ? number : 0;
}

public sealed record TaskUsageSnapshot(long ModelCalls, long InputTokens, long OutputTokens, double CostUsd);

/// <summary>
/// K12: the agent turn that runs in this async flow. Each model call adds its usage here,
/// so AgentTeamSystem can record one task row per turn with time, calls, tokens and cost.
/// </summary>
public sealed class TaskUsageScope
{
    private static readonly AsyncLocal<TaskUsageScope?> CurrentScope = new();
    private readonly object _sync = new();

    public string Label { get; }
    public string Agent { get; }
    private long _modelCalls;
    private long _inputTokens;
    private long _outputTokens;
    private double _costUsd;

    public TaskUsageScope(string label, string agent) { Label = label; Agent = agent; }

    public static TaskUsageScope? Current => CurrentScope.Value;

    /// <summary>Starts a scope for the current async flow and returns the previous scope to restore.</summary>
    public static TaskUsageScope? Begin(TaskUsageScope scope)
    {
        var previous = CurrentScope.Value;
        CurrentScope.Value = scope;
        return previous;
    }

    public static void End(TaskUsageScope? previous) => CurrentScope.Value = previous;

    /// <summary>Adds one model call to the scope of the current async flow. Does nothing outside a turn.</summary>
    public static void Record(AiChatUsage usage) => CurrentScope.Value?.Add(usage);

    public void Add(AiChatUsage usage)
    {
        lock (_sync)
        {
            _modelCalls++;
            _inputTokens += Math.Max(0, usage.InputTokens);
            _outputTokens += Math.Max(0, usage.OutputTokens);
            _costUsd += Math.Max(0, usage.CostUsd);
        }
    }

    public TaskUsageSnapshot Snapshot()
    {
        lock (_sync) return new TaskUsageSnapshot(_modelCalls, _inputTokens, _outputTokens, Math.Round(_costUsd, 8));
    }
}

/// <summary>K12: one finished turn as the sidecar's usage.record_task route takes it.</summary>
public sealed record TaskUsageRecord(
    string Label, string Agent, string Status, string TaskId,
    double StartedAt, double EndedAt, double DurationS,
    long ModelCalls, long InputTokens, long OutputTokens, double CostUsd);

public interface ITaskUsageSink
{
    Task RecordAsync(TaskUsageRecord record, CancellationToken ct = default);
}

/// <summary>K12: writes a finished turn into the sidecar's task metric store, which feeds usage.report.</summary>
public sealed class BridgeTaskUsageSink : ITaskUsageSink
{
    private readonly BridgeClient _bridge;
    public BridgeTaskUsageSink(BridgeClient bridge) { _bridge = bridge; }

    public Task RecordAsync(TaskUsageRecord record, CancellationToken ct = default)
    {
        var payload = new Dictionary<string, object?>
        {
            ["label"] = record.Label,
            ["agent"] = record.Agent,
            ["status"] = record.Status,
            ["task_id"] = record.TaskId,
            ["started_at"] = record.StartedAt,
            ["ended_at"] = record.EndedAt,
            ["duration_s"] = Math.Round(Math.Max(0, record.DurationS), 3),
            ["model_calls"] = record.ModelCalls,
            ["input_tokens"] = record.InputTokens,
            ["output_tokens"] = record.OutputTokens,
            ["cost_usd"] = Math.Round(Math.Max(0, record.CostUsd), 6),
        };
        return _bridge.CallAsync("usage.record_task", payload, TimeSpan.FromSeconds(5), ct);
    }
}
