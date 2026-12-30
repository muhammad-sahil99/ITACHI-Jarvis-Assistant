using System.Text.Json;
using System.Text.Json.Serialization;
using Jarvis.Core.Bridge;

namespace Jarvis.Core.Usage;

public sealed class UsageReportAgent
{
    public string Agent { get; set; } = "";
    public int Tasks { get; set; }
    public int Ok { get; set; }
    [JsonPropertyName("success_rate")] public double? SuccessRate { get; set; }
    [JsonPropertyName("avg_time_s")] public double? AvgTimeS { get; set; }
    public long Tokens { get; set; }
    [JsonPropertyName("cost_usd")] public double CostUsd { get; set; }
}

public sealed class UsageReportTaskRow
{
    public string Id { get; set; } = "";
    [JsonPropertyName("task_id")] public string TaskId { get; set; } = "";
    public string Label { get; set; } = "";
    public string Agent { get; set; } = "";
    public string Status { get; set; } = "";
    public bool Ok { get; set; }
    [JsonPropertyName("duration_s")] public double DurationS { get; set; }
    [JsonPropertyName("model_calls")] public long ModelCalls { get; set; }
    public long Tokens { get; set; }
    [JsonPropertyName("input_tokens")] public long InputTokens { get; set; }
    [JsonPropertyName("output_tokens")] public long OutputTokens { get; set; }
    [JsonPropertyName("cost_usd")] public double CostUsd { get; set; }
    [JsonPropertyName("recorded_at")] public double RecordedAt { get; set; }

    /// <summary>Local time of the turn, or a dash when the sidecar sent no timestamp.</summary>
    [JsonIgnore] public string When => RecordedAt > 0 ? DateTimeOffset.FromUnixTimeSeconds((long)RecordedAt).ToLocalTime().ToString("MM-dd HH:mm") : "—";
}

public sealed class UsageReportTasks
{
    public List<UsageReportTaskRow> Records { get; set; } = new();
    public int Count { get; set; }
    [JsonPropertyName("success_rate")] public double? SuccessRate { get; set; }
    [JsonPropertyName("avg_time_s")] public double? AvgTimeS { get; set; }
    [JsonPropertyName("total_tokens")] public long TotalTokens { get; set; }
    [JsonPropertyName("total_cost_usd")] public double TotalCostUsd { get; set; }
    [JsonPropertyName("by_agent")] public List<UsageReportAgent> ByAgent { get; set; } = new();
    public string Error { get; set; } = "";

    [JsonIgnore] public string Summary => Count == 0
        ? "No task turns recorded yet. Send a chat message or run an agent, then refresh."
        : string.Format(System.Globalization.CultureInfo.InvariantCulture,
            "{0} task{1} · success {2}% · avg time {3:0.00} s · {4} tokens · ${5:0.0000}",
            Count, Count == 1 ? "" : "s", SuccessRate.HasValue ? (SuccessRate.Value * 100).ToString("0.#", System.Globalization.CultureInfo.InvariantCulture) : "—",
            AvgTimeS ?? 0, TotalTokens, TotalCostUsd);
}

public sealed class UsageReportProviders
{
    public List<JsonElement> Rows { get; set; } = new();
    [JsonPropertyName("totals")] public UsageReportProviderTotals Totals { get; set; } = new();
    public string Error { get; set; } = "";
}

public sealed class UsageReportProviderTotals
{
    public int Requests { get; set; }
    [JsonPropertyName("failed_requests")] public int FailedRequests { get; set; }
    [JsonPropertyName("success_rate")] public double? SuccessRate { get; set; }
    [JsonPropertyName("input_tokens")] public long InputTokens { get; set; }
    [JsonPropertyName("output_tokens")] public long OutputTokens { get; set; }
    [JsonPropertyName("cost_usd")] public double CostUsd { get; set; }
}

/// <summary>K12: the sidecar's usage.report reply — provider rows plus the recorded task turns.</summary>
public sealed class UsageReport
{
    public bool Ok { get; set; }
    [JsonPropertyName("generated_at")] public string GeneratedAt { get; set; } = "";
    public UsageReportProviders Providers { get; set; } = new();
    public UsageReportTasks Tasks { get; set; } = new();
}

/// <summary>Typed access to the K12 usage report.</summary>
public sealed class UsageReportClient
{
    private readonly BridgeClient _bridge;

    public UsageReportClient(BridgeClient bridge) { _bridge = bridge; }

    public static UsageReport Parse(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) throw new BridgeException("bad_report", "The usage report is not an object.");
        return data.Deserialize<UsageReport>(BridgeClient.Json) ?? new UsageReport();
    }

    public async Task<UsageReport> GetAsync(CancellationToken ct = default)
    {
        var r = await _bridge.CallAsync("usage.report", new { }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        return Parse(r);
    }
}
