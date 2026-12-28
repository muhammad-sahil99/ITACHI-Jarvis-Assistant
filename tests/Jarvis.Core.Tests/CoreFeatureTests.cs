using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group A host checks: global stop, risk classes, switches and the tool guide.</summary>
public class CoreFeatureTests
{
    private sealed class TestGateway : IActionGateway
    {
        public List<PlannedAction> Executed { get; } = new();
        public Func<PlannedAction, ActionResult> Execute { get; set; } = _ => new ActionResult(true, "executed");
        public Func<PlannedAction, ActionResult, VerificationResult> Verify { get; set; } = (_, _) => VerificationResult.Confirmed("read-back passed");

        public Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default)
        {
            lock (Executed) Executed.Add(action);
            return Task.FromResult(Execute(action));
        }

        public Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default) => Task.FromResult(Verify(action, execution));
    }

    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase)
        {
            ["H1"] = true, ["H2"] = false, ["H3"] = false, ["H4"] = true, ["H5"] = true,
            ["A1"] = true, ["A2"] = true, ["A3"] = true, ["A4"] = true, ["A5"] = true, ["A6"] = true, ["A7"] = true, ["A8"] = true,
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static PlannedAction Click() => new()
    {
        Method = "browser.click", Target = "Send", Risk = "write",
        Args = new() { ["tab_id"] = "tab-1", ["name"] = "Send" },
    };

    // ---------- A8: global stop ----------

    [Fact]
    public async Task A8_stopped_result_halts_the_method_ladder_at_once()
    {
        var gateway = new TestGateway
        {
            Execute = _ => new ActionResult(false, "JARVIS was stopped by the user.", default, "stopped"),
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags());

        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.False(outcome.Verified);
        Assert.Equal("stopped", outcome.BlockCode);
        Assert.Single(gateway.Executed); // no dom_click or desktop click after the stop
        Assert.Contains("stopped", outcome.Detail);
    }

    [Fact]
    public void A8_switch_is_on_by_default_and_can_be_turned_off()
    {
        Assert.True(new FeatureFlags().IsEnabled("A8"));
        Assert.True(new FeatureFlags().IsEnabled("A4"));
        Assert.True(new FeatureFlags().IsEnabled("A7"));
        Assert.True(new FeatureFlags().IsEnabled("E2"));
        Assert.True(new FeatureFlags().IsEnabled("E6"));
        Assert.True(new FeatureFlags().IsEnabled("C2"));
        Assert.True(new FeatureFlags().IsEnabled("C3"));
        Assert.True(new FeatureFlags().IsEnabled("C6"));
        Assert.True(new FeatureFlags().IsEnabled("D4"));
        Assert.False(Flags("A8").IsEnabled("A8"));
    }

    // ---------- H3 risk classes for the new tool families ----------

    [Theory]
    [InlineData("terminal.run", "confirm")]
    [InlineData("terminal.start", "confirm")]
    [InlineData("terminal.list", "read")]
    [InlineData("file.read", "read")]
    [InlineData("file.search", "read")]
    [InlineData("file.write", "write")]
    [InlineData("file.edit", "write")]
    [InlineData("file.delete", "delete")]
    [InlineData("office.word", "write")]
    [InlineData("office.access", "read")]
    [InlineData("office.outlook", "write")]
    [InlineData("desktop.uia_tree", "read")]
    [InlineData("desktop.list_windows", "read")]
    [InlineData("desktop.launch", "write")]
    [InlineData("browser.screenshot", "read")]
    [InlineData("ai.vision", "read")]
    [InlineData("web.search", "read")]
    [InlineData("web.fetch", "read")]
    public void A_risk_classifier_covers_new_methods(string method, string expected)
    {
        var args = new Dictionary<string, object?> { ["action"] = method.StartsWith("office.access") ? "query" : method.StartsWith("office.outlook") ? "draft" : "create" };
        var (risk, _) = RiskClassifier.ClassifyFor(method, "target", args);
        Assert.Equal(expected, risk);
    }

    [Fact]
    public void A_file_delete_is_delete_with_or_without_recycle()
    {
        var (risk, _) = RiskClassifier.ClassifyFor("file.delete", "notes.txt", new Dictionary<string, object?>());
        Assert.Equal("delete", risk);
        var (permanent, _) = RiskClassifier.ClassifyFor("file.delete", "notes.txt", new Dictionary<string, object?> { ["recycle"] = false });
        Assert.Equal("delete", permanent);
        Assert.True(ApprovalBroker.NeedsApproval(risk));
        Assert.True(ApprovalBroker.NeedsApproval("confirm"));
    }

    // ---------- tool guide follows switches ----------

    private static AgentTurnContext Context() => new(
        new AgentProfile("Pilot", AgentRoles.BrowserPilot, AgentRoster.InstructionsFor(AgentRoles.BrowserPilot)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(),
        Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    [Fact]
    public void Guide_names_group_a_tools_only_when_their_switch_is_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(Context(), Flags()).Select(m => m.Content));
        foreach (string tool in new[] { "desktop.uia_tree", "desktop.uia_type", "desktop.list_windows", "desktop.launch", "desktop.dialogs", "terminal.run", "file.delete", "file.search", "office.word", "office.outlook", "office.access", "ai.vision", "browser.screenshot" })
            Assert.Contains(tool, on);

        string off = string.Join("\n", LlmAgentBrain.BuildMessages(Context(), Flags("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8")).Select(m => m.Content));
        foreach (string tool in new[] { "desktop.uia_tree", "desktop.uia_type", "desktop.list_windows", "terminal.run", "file.delete", "office.word", "ai.vision", "browser.screenshot" })
            Assert.DoesNotContain(tool, off);
        Assert.Contains("desktop.focus", off); // base desktop tools stay
        Assert.Contains("browser.open_tab", off);
    }
}
