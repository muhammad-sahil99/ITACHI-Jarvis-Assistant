using System.Collections.Concurrent;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Bridge;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;
using Jarvis.Core.Providers;
using Jarvis.Core.Usage;

namespace Jarvis.Core.Tests;

/// <summary>K12: the app records task time, model calls, tokens and cost per agent turn.</summary>
public class UsageTaskTests
{
    private sealed class OkGateway : IActionGateway
    {
        public Func<PlannedAction, VerificationResult> Verify { get; set; } = _ => new VerificationResult(true, "read-back confirmed");
        public Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default) => Task.FromResult(new ActionResult(true, "executed"));
        public Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default) => Task.FromResult(Verify(action));
    }

    private sealed class MeteredChat : IAiChat, IPurposeAwareChat
    {
        private readonly Func<IReadOnlyList<AiChatMessage>, string> _reply;
        private readonly AiChatUsage _usage;
        public MeteredChat(Func<IReadOnlyList<AiChatMessage>, string> reply, AiChatUsage? usage = null)
        {
            _reply = reply;
            _usage = usage ?? new AiChatUsage("fake-1", "fake", 100, 40, 0.002);
        }

        public Task<string> ChatAsync(IReadOnlyList<AiChatMessage> messages, string? model = null, string? provider = null, CancellationToken ct = default)
            => ChatAsync(messages, model, provider, null, ct);

        // Mimics BridgeAiChat: each call adds its usage to the turn that is running in this async flow.
        public Task<string> ChatAsync(IReadOnlyList<AiChatMessage> messages, string? model, string? provider, string? purpose, CancellationToken ct = default)
        {
            TaskUsageScope.Record(_usage);
            return Task.FromResult(_reply(messages));
        }
    }

    private sealed class ScriptedBrain : IAgentBrain
    {
        private readonly Dictionary<string, Func<AgentTurnContext, AgentDecision>> _handlers = new(StringComparer.OrdinalIgnoreCase);
        public ScriptedBrain On(string name, Func<AgentTurnContext, AgentDecision> handler) { _handlers[name] = handler; return this; }
        public Task<AgentDecision> DecideAsync(AgentTurnContext context, CancellationToken ct = default)
        {
            TaskUsageScope.Record(new AiChatUsage("fake-1", "fake", 60, 20, 0.001));
            if (!_handlers.TryGetValue(context.Profile.Name, out var handler)) throw new InvalidOperationException("No scripted decision for " + context.Profile.Name);
            return Task.FromResult(handler(context));
        }
    }

    private sealed class CollectingSink : ITaskUsageSink
    {
        public ConcurrentQueue<TaskUsageRecord> Records { get; } = new();
        public Task RecordAsync(TaskUsageRecord record, CancellationToken ct = default) { Records.Enqueue(record); return Task.CompletedTask; }
    }

    private sealed class ThrowingSink : ITaskUsageSink
    {
        public int Attempts;
        public Task RecordAsync(TaskUsageRecord record, CancellationToken ct = default) { Interlocked.Increment(ref Attempts); throw new InvalidOperationException("metrics write failed"); }
    }

    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase) { ["K12"] = true, ["J5"] = true };
        foreach (string id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static async Task<TaskUsageRecord> FirstRecordAsync(CollectingSink sink, Func<TaskUsageRecord, bool> match, string what)
    {
        await TestWorkspace.WaitUntilAsync(() => sink.Records.Any(match), what);
        return sink.Records.First(match);
    }

    [Fact]
    public async Task Chef_chat_turn_is_recorded_with_time_model_calls_tokens_and_cost()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("k12-chef"));
        var harness = new TaskHarness(new OkGateway(), new AutoApprovePolicy());
        var brain = new LlmAgentBrain(new MeteredChat(_ => "{\"done\":true,\"final\":\"At your service.\"}"));
        var sink = new CollectingSink();
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags(), usageSink: sink);

        string reply = await system.AskChefAsync("Write the weekly summary").WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal("At your service.", reply);

        var record = await FirstRecordAsync(sink, _ => true, "chef usage record");
        Assert.Equal("Chef", record.Agent);
        Assert.Equal("Write the weekly summary", record.Label);
        Assert.Equal("completed", record.Status);
        Assert.StartsWith("chat-", record.TaskId);
        Assert.Equal(1, record.ModelCalls);
        Assert.Equal(100, record.InputTokens);
        Assert.Equal(40, record.OutputTokens);
        Assert.Equal(0.002, record.CostUsd, 6);
        Assert.True(record.DurationS >= 0);
        Assert.True(record.EndedAt >= record.StartedAt && record.StartedAt > 0);
    }

    [Fact]
    public async Task Delegated_worker_turn_is_recorded_under_its_agent_name_and_task_title()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("k12-worker"));
        var harness = new TaskHarness(new OkGateway(), new AutoApprovePolicy());
        var brain = new ScriptedBrain()
            .On("Chef", _ => new AgentDecision { Delegations = { new Delegation { To = "Maya", Goal = "Check the quote totals in the sheet", Title = "Check the quote" } } })
            .On("Maya", _ => new AgentDecision { Done = true, Final = "Totals are correct." });
        var sink = new CollectingSink();
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags(), usageSink: sink);

        string reply = await system.AskChefAsync("Have Maya check the quote").WaitAsync(TimeSpan.FromSeconds(5));
        Assert.False(string.IsNullOrWhiteSpace(reply));

        var worker = await FirstRecordAsync(sink, r => r.Agent == "Maya", "worker usage record");
        Assert.Equal("Check the quote", worker.Label);
        Assert.Equal("completed", worker.Status);
        Assert.Equal(1, worker.ModelCalls);
        Assert.Equal(60, worker.InputTokens);
        Assert.Equal(20, worker.OutputTokens);
        Assert.Equal(0.001, worker.CostUsd, 6);
        Assert.StartsWith("task-", worker.TaskId);
        var chef = await FirstRecordAsync(sink, r => r.Agent == "Chef", "chef usage record");
        Assert.Equal("Have Maya check the quote", chef.Label);
        Assert.Equal("completed", chef.Status);
    }

    [Fact]
    public async Task Failed_turn_is_recorded_as_failed_and_a_broken_sink_does_not_break_the_reply()
    {
        var harness = new TaskHarness(new OkGateway { Verify = _ => new VerificationResult(false, "button not found") }, new AutoApprovePolicy());
        var brain = new LlmAgentBrain(new MeteredChat(_ => "{\"done\":false,\"actions\":[{\"method\":\"browser.open_tab\",\"target\":\"Example\",\"args\":{\"url\":\"https://example.com\"},\"risk\":\"read\"}]}"));
        var sink = new CollectingSink();
        await using (var system = new AgentTeamSystem(brain, harness, new MemoryStore(TestWorkspace.NewDbPath("k12-failed")), features: Flags(), usageSink: sink))
        {
            string reply = await system.AskChefAsync("Open example.com").WaitAsync(TimeSpan.FromSeconds(5));
            Assert.Contains("could not finish", reply, StringComparison.OrdinalIgnoreCase);
            var record = await FirstRecordAsync(sink, _ => true, "failed usage record");
            Assert.Equal("failed", record.Status);
            Assert.True(record.ModelCalls >= 1);
            Assert.True(record.InputTokens > 0);
        }

        var throwing = new ThrowingSink();
        await using (var system = new AgentTeamSystem(new LlmAgentBrain(new MeteredChat(_ => "{\"done\":true,\"final\":\"Still answered.\"}")), new TaskHarness(new OkGateway(), new AutoApprovePolicy()),
            new MemoryStore(TestWorkspace.NewDbPath("k12-throw")), features: Flags(), usageSink: throwing))
        {
            string reply = await system.AskChefAsync("Hello").WaitAsync(TimeSpan.FromSeconds(5));
            Assert.Equal("Still answered.", reply);
            await TestWorkspace.WaitUntilAsync(() => Volatile.Read(ref throwing.Attempts) >= 1, "sink attempt");
        }
    }

    [Fact]
    public async Task K12_switch_off_records_nothing()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("k12-off"));
        var harness = new TaskHarness(new OkGateway(), new AutoApprovePolicy());
        var brain = new LlmAgentBrain(new MeteredChat(_ => "{\"done\":true,\"final\":\"Done.\"}"));
        var sink = new CollectingSink();
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags("K12"), usageSink: sink);

        string reply = await system.AskChefAsync("Hello").WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal("Done.", reply);
        await Task.Delay(150);
        Assert.Empty(sink.Records);
    }

    [Fact]
    public void Usage_is_parsed_from_the_ai_chat_reply_and_ignored_without_a_scope()
    {
        using var withUsage = JsonDocument.Parse("{\"content\":\"hi\",\"model\":\"gpt-x\",\"provider_id\":\"openai\",\"usage\":{\"input_tokens\":120,\"output_tokens\":30,\"cost_usd\":0.00036}}");
        var parsed = AiChatUsage.Parse(withUsage.RootElement);
        Assert.NotNull(parsed);
        Assert.Equal("gpt-x", parsed!.Model);
        Assert.Equal("openai", parsed.ProviderId);
        Assert.Equal(120, parsed.InputTokens);
        Assert.Equal(30, parsed.OutputTokens);
        Assert.Equal(0.00036, parsed.CostUsd, 8);

        using var withoutUsage = JsonDocument.Parse("{\"content\":\"hi\"}");
        var empty = AiChatUsage.Parse(withoutUsage.RootElement);
        Assert.NotNull(empty);
        Assert.Equal(0, empty!.InputTokens + empty.OutputTokens);
        Assert.Equal(0, empty.CostUsd);
        using var notObject = JsonDocument.Parse("\"plain text\"");
        Assert.Null(AiChatUsage.Parse(notObject.RootElement));

        // A model call outside a task turn must not throw or leak into another scope.
        Assert.Null(TaskUsageScope.Current);
        TaskUsageScope.Record(parsed);

        var scope = new TaskUsageScope("t", "Chef");
        var previous = TaskUsageScope.Begin(scope);
        TaskUsageScope.Record(parsed);
        TaskUsageScope.Record(parsed);
        TaskUsageScope.End(previous);
        var snapshot = scope.Snapshot();
        Assert.Equal(2, snapshot.ModelCalls);
        Assert.Equal(240, snapshot.InputTokens);
        Assert.Equal(60, snapshot.OutputTokens);
        Assert.Equal(0.00072, snapshot.CostUsd, 8);
        Assert.Null(TaskUsageScope.Current);
    }

    [Fact]
    public void Usage_report_client_parses_task_rows_summary_and_agents()
    {
        using var doc = JsonDocument.Parse("""
        {"ok":true,"generated_at":"2026-12-30 10:00 UTC",
         "providers":{"rows":[],"totals":{"requests":0,"failed_requests":0,"success_rate":null,"input_tokens":0,"output_tokens":0,"cost_usd":0},"error":""},
         "tasks":{"count":2,"success_rate":0.5,"avg_time_s":3.5,"total_tokens":300,"total_cost_usd":0.01,
           "records":[
             {"id":"a1","task_id":"chat-1","label":"Say hello","agent":"Chef","status":"completed","ok":true,"duration_s":1.5,"model_calls":1,"tokens":150,"input_tokens":120,"output_tokens":30,"cost_usd":0.004,"recorded_at":1790000000},
             {"id":"a2","task_id":"task-2","label":"Open example.com","agent":"Maya","status":"failed","ok":false,"duration_s":5.5,"model_calls":2,"tokens":150,"input_tokens":100,"output_tokens":50,"cost_usd":0.006,"recorded_at":1790000010}],
           "by_agent":[{"agent":"Chef","tasks":1,"ok":1,"success_rate":1.0,"avg_time_s":1.5,"tokens":150,"cost_usd":0.004}],
           "error":""}}
        """);
        var report = UsageReportClient.Parse(doc.RootElement);
        Assert.True(report.Ok);
        Assert.Equal("2026-12-30 10:00 UTC", report.GeneratedAt);
        Assert.Equal(2, report.Tasks.Count);
        Assert.Equal(0.5, report.Tasks.SuccessRate!.Value, 4);
        Assert.Equal(3.5, report.Tasks.AvgTimeS!.Value, 4);
        Assert.Equal(300, report.Tasks.TotalTokens);
        Assert.Equal(0.01, report.Tasks.TotalCostUsd, 6);

        var first = report.Tasks.Records[0];
        Assert.Equal("Say hello", first.Label);
        Assert.Equal("Chef", first.Agent);
        Assert.Equal("completed", first.Status);
        Assert.True(first.Ok);
        Assert.Equal(150, first.Tokens);
        Assert.Equal(1.5, first.DurationS, 4);
        Assert.Equal(1, first.ModelCalls);
        Assert.Equal(0.004, first.CostUsd, 6);
        Assert.NotEqual("—", first.When);

        var second = report.Tasks.Records[1];
        Assert.Equal("Maya", second.Agent);
        Assert.False(second.Ok);
        Assert.Equal("failed", second.Status);
        Assert.Equal("Chef", report.Tasks.ByAgent[0].Agent);
        Assert.Equal(150, report.Tasks.ByAgent[0].Tokens);

        // The summary line shown in the Usage view carries count, success rate, time, tokens and cost.
        Assert.Contains("2 tasks", report.Tasks.Summary);
        Assert.Contains("success 50%", report.Tasks.Summary);
        Assert.Contains("avg time 3.50 s", report.Tasks.Summary);
        Assert.Contains("300 tokens", report.Tasks.Summary);
        Assert.Contains("$0.0100", report.Tasks.Summary);
        Assert.Equal("No task turns recorded yet. Send a chat message or run an agent, then refresh.", new UsageReportTasks().Summary);

        // A missing timestamp shows a dash, not a 1970 date.
        Assert.Equal("—", new UsageReportTaskRow().When);
        // Non-object replies are rejected so the view can show an error instead of empty rows.
        using var bad = JsonDocument.Parse("[]");
        Assert.Throws<BridgeException>(() => UsageReportClient.Parse(bad.RootElement));
    }

    private static int FreePort()
    {
        var probe = new TcpListener(IPAddress.Loopback, 0);
        probe.Start();
        int port = ((IPEndPoint)probe.LocalEndpoint).Port;
        probe.Stop();
        return port;
    }

    [Fact]
    public async Task Real_sidecar_records_an_app_turn_and_usage_report_reads_it_back()
    {
        string home = TestWorkspace.TempDir("k12-e2e");
        int port = FreePort();
        var listener = new HttpListener();
        listener.Prefixes.Add($"http://127.0.0.1:{port}/");
        listener.Start();
        string decision = JsonSerializer.Serialize("{\"say\":\"\",\"final\":\"Hello from the fake model.\",\"done\":true}");
        var server = Task.Run(async () =>
        {
            while (listener.IsListening)
            {
                HttpListenerContext ctx;
                try { ctx = await listener.GetContextAsync(); } catch { break; }
                string body = "{\"choices\":[{\"message\":{\"role\":\"assistant\",\"content\":" + decision + "}}],\"usage\":{\"prompt_tokens\":120,\"completion_tokens\":30}}";
                byte[] bytes = Encoding.UTF8.GetBytes(body);
                ctx.Response.StatusCode = 200;
                ctx.Response.ContentType = "application/json";
                ctx.Response.ContentLength64 = bytes.Length;
                await ctx.Response.OutputStream.WriteAsync(bytes);
                ctx.Response.Close();
            }
        });

        var options = new BridgeOptions
        {
            FileName = "python3",
            Arguments = "-m jarvis_ai.sidecar",
            WorkingDirectory = TestWorkspace.RepoRoot,
            Environment = new Dictionary<string, string?>
            {
                ["PYTHONPATH"] = Path.Combine(TestWorkspace.RepoRoot, "python"),
                ["JARVIS_HOME"] = home,
                ["PYTHONDONTWRITEBYTECODE"] = "1",
                ["PYTHONUNBUFFERED"] = "1",
            },
        };
        try
        {
            await using var bridge = BridgeClient.Start(options);
            await bridge.InitializeAsync();
            var providers = new ProviderClient(bridge);
            await providers.ConfigureAsync("fake", new Dictionary<string, object?>
            {
                ["label"] = "Fake local model",
                ["type"] = "openai_compatible",
                ["base_url"] = $"http://127.0.0.1:{port}/v1",
                ["models"] = new[] { "fake-1" },
                ["priority"] = 100,
                ["managed_quotas"] = true,
                ["model_info"] = new Dictionary<string, object?>
                {
                    ["fake-1"] = new Dictionary<string, object?> { ["input_per_million"] = 2.0, ["output_per_million"] = 4.0, ["context"] = 8000, ["tools"] = true, ["vision"] = false },
                },
            });
            await providers.AddKeyAsync("fake", "fake-key-0001", "k12 test key");

            var features = FeatureFlags.FromBridge(bridge);
            Assert.True(features.IsEnabled("K12"));
            var brain = new LlmAgentBrain(new BridgeAiChat(bridge), features: features);
            var harness = new TaskHarness(new OkGateway(), new AutoApprovePolicy());
            await using var system = new AgentTeamSystem(brain, harness, new MemoryStore(TestWorkspace.NewDbPath("k12-e2e")), features: features, usageSink: new BridgeTaskUsageSink(bridge));

            string reply = await system.AskChefAsync("Say hello").WaitAsync(TimeSpan.FromSeconds(30));
            Assert.Equal("Hello from the fake model.", reply);

            JsonElement report = default;
            await TestWorkspace.WaitUntilAsync(() =>
            {
                report = bridge.CallAsync("usage.report", new { }, TimeSpan.FromSeconds(10)).GetAwaiter().GetResult();
                return report.GetProperty("tasks").GetProperty("count").GetInt32() >= 1;
            }, "usage.report shows the recorded turn", 8000);

            var tasks = report.GetProperty("tasks");
            Assert.Equal(1, tasks.GetProperty("count").GetInt32());
            var row = tasks.GetProperty("records")[0];
            Assert.Equal("Say hello", row.GetProperty("label").GetString());
            Assert.Equal("Chef", row.GetProperty("agent").GetString());
            Assert.Equal("completed", row.GetProperty("status").GetString());
            Assert.True(row.GetProperty("ok").GetBoolean());
            Assert.Equal(1, row.GetProperty("model_calls").GetInt32());
            Assert.Equal(120, row.GetProperty("input_tokens").GetInt32());
            Assert.Equal(30, row.GetProperty("output_tokens").GetInt32());
            Assert.Equal(150, row.GetProperty("tokens").GetInt32());
            Assert.Equal(0.00036, row.GetProperty("cost_usd").GetDouble(), 8);
            Assert.True(row.GetProperty("duration_s").GetDouble() >= 0);
            Assert.StartsWith("chat-", row.GetProperty("task_id").GetString());
            Assert.Equal(0.00036, tasks.GetProperty("total_cost_usd").GetDouble(), 8);
            Assert.Equal(1.0, tasks.GetProperty("success_rate").GetDouble(), 4);

            var agents = tasks.GetProperty("by_agent");
            Assert.Equal("Chef", agents[0].GetProperty("agent").GetString());
            Assert.Equal(1, agents[0].GetProperty("tasks").GetInt32());
            Assert.Equal(150, agents[0].GetProperty("tokens").GetInt32());

            // The app's UsageReportClient reads the same rows that the Usage view shows.
            var clientReport = await new UsageReportClient(bridge).GetAsync();
            Assert.Equal(1, clientReport.Tasks.Count);
            Assert.Equal(1.0, clientReport.Tasks.SuccessRate!.Value, 4);
            Assert.Equal(150, clientReport.Tasks.TotalTokens);
            Assert.Equal(0.00036, clientReport.Tasks.TotalCostUsd, 8);
            var shown = Assert.Single(clientReport.Tasks.Records);
            Assert.Equal("Say hello", shown.Label);
            Assert.Equal("Chef", shown.Agent);
            Assert.Equal("completed", shown.Status);
            Assert.True(shown.Ok);
            Assert.Equal(150, shown.Tokens);
            Assert.Equal(0.00036, shown.CostUsd, 8);
            Assert.Contains("1 task · success 100%", clientReport.Tasks.Summary);
            Assert.Contains("150 tokens", clientReport.Tasks.Summary);

            // The provider side of the same report comes from the real quota ledger.
            var providerRows = report.GetProperty("providers").GetProperty("rows");
            Assert.Equal("fake", providerRows[0].GetProperty("provider_id").GetString());
            Assert.Equal(120, providerRows[0].GetProperty("input_tokens").GetInt32());
            Assert.Equal(0.00036, providerRows[0].GetProperty("cost_usd").GetDouble(), 8);

            // The row is in the real task metric file, owner-only, with no prompt text.
            string metricsPath = Path.Combine(home, "task_metrics.json");
            Assert.True(File.Exists(metricsPath));
            string saved = File.ReadAllText(metricsPath);
            Assert.Contains("\"label\": \"Say hello\"", saved);
            Assert.DoesNotContain("fake-key-0001", saved);
        }
        finally
        {
            try { listener.Stop(); listener.Close(); } catch { }
            try { await server.WaitAsync(TimeSpan.FromSeconds(3)); } catch { }
        }
    }
}
