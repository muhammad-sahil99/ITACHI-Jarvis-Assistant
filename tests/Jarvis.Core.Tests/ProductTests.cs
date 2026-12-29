using System.Collections.Concurrent;
using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group J host checks: J5 task checkpoints and resume, J4/J5/J6 switches and guide lines, policy files.</summary>
public class ProductTests
{
    private sealed class ScriptedBrain : IAgentBrain
    {
        public ConcurrentQueue<AgentTurnContext> ChefContexts { get; } = new();
        public Func<AgentTurnContext, AgentDecision> Chef { get; set; } = _ => new AgentDecision { Done = true, Final = "ok" };
        public Task<AgentDecision> DecideAsync(AgentTurnContext context, CancellationToken ct = default)
        {
            if (context.Profile.Role == AgentRoles.Chef)
            {
                ChefContexts.Enqueue(context);
                return Task.FromResult(Chef(context));
            }
            return Task.FromResult(new AgentDecision { Say = "Standing by." });
        }
    }

    private sealed class ScriptedGateway : IActionGateway
    {
        public bool ClickWorks { get; set; }
        public Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default) => Task.FromResult(new ActionResult(true, "ran " + action.Method));
        public Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default)
        {
            bool ok = action.Method == "browser.open_tab" || (action.Method == "browser.click" && ClickWorks);
            return Task.FromResult(ok
                ? new VerificationResult(true, "Read-back confirmed " + action.Method + ".", default, VerificationState.Verified)
                : new VerificationResult(false, "The click did not change the page.", default, VerificationState.Failed));
        }
    }

    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase)
        {
            ["H1"] = true, ["H2"] = true, ["H3"] = true, ["H4"] = true, ["H5"] = true,
            ["A1"] = true, ["A2"] = true, ["A3"] = true, ["A4"] = true, ["A5"] = true, ["A6"] = true, ["A7"] = true, ["A8"] = true,
            ["B1"] = true, ["B2"] = true, ["B3"] = true, ["B4"] = true, ["B5"] = true, ["B6"] = true, ["B7"] = true,
            ["C1"] = true, ["C2"] = true, ["C3"] = true, ["C4"] = true, ["C5"] = true, ["C6"] = true,
            ["D1"] = true, ["D2"] = true, ["D3"] = true, ["D4"] = true,
            ["E1"] = true, ["E2"] = true, ["E3"] = true, ["E4"] = true, ["E5"] = true, ["E6"] = true,
            ["F1"] = true, ["F2"] = true, ["F3"] = true, ["F4"] = true, ["I1"] = true, ["I2"] = true,
            ["J4"] = true, ["J5"] = true, ["J6"] = true,
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    private static PlannedAction OpenTab() => new()
    {
        Method = "browser.open_tab", Target = "Example Domain", Args = new() { ["url"] = "https://example.com/" }, Risk = "read",
    };

    private static PlannedAction Click() => new()
    {
        Method = "browser.click", Target = "Send button",
        Args = new() { ["tab_id"] = "tab-1", ["name"] = "Send", ["fallback_point"] = new Dictionary<string, object?> { ["x"] = 120, ["y"] = 340 } }, Risk = "write",
    };

    [Fact]
    public void J_switches_are_on_for_consent_checkpoints_and_benchmark_only()
    {
        var flags = new FeatureFlags();
        Assert.True(flags.IsEnabled("J4"));
        Assert.True(flags.IsEnabled("J5"));
        Assert.True(flags.IsEnabled("J6"));
        Assert.False(flags.IsEnabled("J2")); // signing needs a certificate
        Assert.False(flags.IsEnabled("J3")); // no SaaS backend
        Assert.False(Flags("J5").IsEnabled("J5"));
    }

    [Fact]
    public void J_policy_terms_and_signing_script_exist()
    {
        string privacy = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "PRIVACY.md"));
        string terms = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "TERMS.md"));
        foreach (var text in new[] { privacy, terms })
        {
            Assert.Contains("Version 1", text);
            Assert.Contains("not legal advice", text);
        }
        Assert.Contains("%LOCALAPPDATA%\\Jarvis", privacy);
        Assert.Contains("no telemetry", privacy);
        string sign = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "windows", "sign.ps1"));
        Assert.Contains("signtool", sign);
        Assert.Contains("JARVIS_SIGN_CERT", sign);
        Assert.Contains("No signing certificate is set", sign);
        string package = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "windows", "package.ps1"));
        Assert.Contains("'PRIVACY.md', 'TERMS.md'", package);
    }

    [Fact]
    public void J5_guide_names_resume_commands_only_when_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("/resume <id>", on);
        Assert.Contains("/checkpoints", on);
        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("J5")).Select(m => m.Content));
        Assert.DoesNotContain("/resume", off);
        Assert.DoesNotContain("/checkpoints", off);
    }

    [Fact]
    public void J5_checkpoint_store_saves_lists_and_moves_damaged_file_aside()
    {
        string dir = TestWorkspace.TempDir("j5-store");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        Assert.Empty(store.List());
        var first = store.Save(new TaskCheckpoint { Id = "cp-1", Goal = "First task", Status = "blocked", Note = "stuck" });
        var second = store.Save(new TaskCheckpoint { Id = "cp-2", Goal = "Second task", Status = "in_progress" });
        first.Steps.Add(new CheckpointStep { Method = "browser.open_tab", Target = "Example Domain", Detail = "Read-back confirmed." });
        store.Save(first);
        Assert.Equal(2, store.List().Count);
        Assert.Equal("First task", store.Get("cp-1")!.Goal);
        Assert.Single(store.Get("cp-1")!.Steps);
        Assert.Null(store.Get("missing"));
        Assert.NotNull(store.LatestUnfinished());
        var reopened = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        Assert.Equal(2, reopened.List().Count); // reads from disk
        second.Status = "completed";
        reopened.Save(second);
        Assert.Equal("cp-1", reopened.LatestUnfinished()!.Id);
        Assert.True(reopened.Remove("cp-1"));
        Assert.False(reopened.Remove("cp-1"));

        // A damaged file is kept under another name, not overwritten.
        string badPath = Path.Combine(dir, "broken.json");
        File.WriteAllText(badPath, "{not json");
        var broken = new TaskCheckpointStore(badPath);
        Assert.Empty(broken.List());
        Assert.False(File.Exists(badPath));
        Assert.NotEmpty(Directory.GetFiles(dir, "broken.json.corrupt-*.json"));
    }

    [Fact]
    public void J5_store_keeps_only_the_newest_fifty_checkpoints()
    {
        string dir = TestWorkspace.TempDir("j5-cap");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        for (int i = 0; i < 55; i++)
            store.Save(new TaskCheckpoint { Id = "cp-" + i.ToString("00"), Goal = "Task " + i, Status = i % 2 == 0 ? "completed" : "blocked" });
        var all = store.List();
        Assert.Equal(50, all.Count);
        Assert.DoesNotContain(all, c => c.Id == "cp-00");
        Assert.Contains(all, c => c.Id == "cp-54");
    }

    [Fact]
    public async Task J5_chef_saves_verified_steps_then_resume_finishes_the_task()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("j5-resume"));
        string dir = TestWorkspace.TempDir("j5-resume");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        var gateway = new ScriptedGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new ScriptedBrain();
        bool resumed = false;
        brain.Chef = ctx =>
        {
            bool isResume = ctx.Inbox.Any(m => m.Payload.ValueKind == System.Text.Json.JsonValueKind.Object
                && m.Payload.TryGetProperty("text", out var t) && t.GetString()!.StartsWith("Resume checkpoint "));
            if (isResume)
            {
                resumed = true;
                return new AgentDecision { Actions = new List<PlannedAction> { Click() }, Done = true, Final = "Finished the remaining step." };
            }
            return new AgentDecision { Actions = new List<PlannedAction> { OpenTab(), Click() } };
        };
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags(), checkpoints: store);

        string first = await system.AskChefAsync("Open the example page and click Send").WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Contains("could not finish", first);
        var saved = Assert.Single(system.GetCheckpoints());
        Assert.Equal("blocked", saved.Status);
        Assert.Equal("Open the example page and click Send", saved.Goal);
        var step = Assert.Single(saved.Steps);
        Assert.Equal("browser.open_tab", step.Method);
        Assert.Contains("click", saved.Note);
        Assert.Equal(saved.Id, store.LatestUnfinished()!.Id);

        gateway.ClickWorks = true;
        string second = await system.ResumeCheckpointAsync(saved.Id).WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Equal("Finished the remaining step.", second);
        Assert.True(resumed);
        var resumeContext = brain.ChefContexts.Last();
        string resumeText = resumeContext.Inbox.Select(m => m.Payload.ValueKind == System.Text.Json.JsonValueKind.Object && m.Payload.TryGetProperty("text", out var t) ? t.GetString() ?? "" : "").Aggregate((a, b) => a + "\n" + b);
        Assert.Contains("Resume checkpoint " + saved.Id, resumeText);
        Assert.Contains("Steps already verified (do not repeat these)", resumeText);
        Assert.Contains("browser.open_tab", resumeText);
        Assert.Contains("Where it stopped:", resumeText);

        var done = store.Get(saved.Id)!;
        Assert.Equal("completed", done.Status);
        Assert.Equal(2, done.Steps.Count);
        Assert.Equal("browser.click", done.Steps[1].Method);
        Assert.Equal("", done.Note);
        Assert.Null(store.LatestUnfinished());
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => system.ResumeCheckpointAsync(saved.Id));
        Assert.Contains("already completed", error.Message);
    }

    [Fact]
    public async Task J5_resume_without_id_uses_newest_unfinished_and_missing_id_fails_clearly()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("j5-latest"));
        string dir = TestWorkspace.TempDir("j5-latest");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        var gateway = new ScriptedGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new ScriptedBrain();
        brain.Chef = ctx => ctx.Inbox.Any(m => m.Payload.ValueKind == System.Text.Json.JsonValueKind.Object && m.Payload.TryGetProperty("text", out var t) && t.GetString()!.StartsWith("Resume checkpoint "))
            ? new AgentDecision { Done = true, Final = "Done from the checkpoint." }
            : new AgentDecision { Actions = new List<PlannedAction> { Click() } };
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags(), checkpoints: store);
        Assert.Empty(system.GetCheckpoints());
        await Assert.ThrowsAsync<KeyNotFoundException>(() => system.ResumeCheckpointAsync());

        await system.AskChefAsync("Click Send on the page").WaitAsync(TimeSpan.FromSeconds(10));
        var cp = Assert.Single(system.GetCheckpoints());
        Assert.Equal("blocked", cp.Status);
        Assert.Empty(cp.Steps); // nothing was verified, so resume says so
        gateway.ClickWorks = true;
        string reply = await system.ResumeCheckpointAsync().WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Equal("Done from the checkpoint.", reply);
        Assert.Contains("No step has been verified yet.", brain.ChefContexts.Last().Inbox.Select(m => m.Payload.ToString()).Aggregate((a, b) => a + b));
        Assert.Equal("completed", store.Get(cp.Id)!.Status);
    }

    [Fact]
    public async Task J5_completed_without_failure_marks_checkpoint_completed()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("j5-done"));
        string dir = TestWorkspace.TempDir("j5-done");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        var gateway = new ScriptedGateway { ClickWorks = true };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new ScriptedBrain
        {
            Chef = _ => new AgentDecision { Actions = new List<PlannedAction> { OpenTab() }, Done = true, Final = "Opened it." },
        };
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags(), checkpoints: store);
        string reply = await system.AskChefAsync("Open Example Domain").WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Equal("Opened it.", reply);
        var cp = Assert.Single(store.List());
        Assert.Equal("completed", cp.Status);
        Assert.Single(cp.Steps);
    }

    [Fact]
    public async Task J5_switch_off_saves_nothing_and_refuses_resume()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("j5-off"));
        string dir = TestWorkspace.TempDir("j5-off");
        var store = new TaskCheckpointStore(Path.Combine(dir, "checkpoints.json"));
        var gateway = new ScriptedGateway { ClickWorks = true };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new ScriptedBrain
        {
            Chef = _ => new AgentDecision { Actions = new List<PlannedAction> { OpenTab() }, Done = true, Final = "Opened it." },
        };
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags("J5"), checkpoints: store);
        string reply = await system.AskChefAsync("Open Example Domain").WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Equal("Opened it.", reply);
        Assert.False(File.Exists(store.FilePath));
        Assert.Empty(system.GetCheckpoints());
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => system.ResumeCheckpointAsync());
        Assert.Contains("J5", error.Message);
    }
}
