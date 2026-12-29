using System.Collections.Concurrent;
using System.Text.Json;
using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group I host checks: I1/I2 switches, risk class, tool guide and hardware alerts routed to Chef.</summary>
public class HardwareTests
{
    private sealed class ScriptedBrain : IAgentBrain
    {
        public ConcurrentQueue<AgentTurnContext> ChefContexts { get; } = new();
        public Task<AgentDecision> DecideAsync(AgentTurnContext context, CancellationToken ct = default)
        {
            if (context.Profile.Role == AgentRoles.Chef)
            {
                ChefContexts.Enqueue(context);
                var alert = context.Inbox.FirstOrDefault(m => m.Kind == "hardware.alert");
                if (alert.Payload.ValueKind == JsonValueKind.Object && alert.Payload.TryGetProperty("text", out var t) && t.ValueKind == JsonValueKind.String)
                    return Task.FromResult(new AgentDecision { Say = "Alert received: " + t.GetString(), Done = true });
            }
            return Task.FromResult(new AgentDecision { Say = "Standing by." });
        }
    }

    private sealed class NoopGateway : IActionGateway
    {
        public Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default) => Task.FromResult(new ActionResult(true, "executed"));
        public Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default) => Task.FromResult(VerificationResult.Confirmed("read-back passed"));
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
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    [Fact]
    public void I_switches_are_on_by_default_and_can_be_turned_off()
    {
        var flags = new FeatureFlags();
        Assert.True(flags.IsEnabled("I1"));
        Assert.True(flags.IsEnabled("I2"));
        Assert.False(Flags("I1").IsEnabled("I1"));
        Assert.False(Flags("I2").IsEnabled("I2"));
    }

    [Fact]
    public void I_hardware_status_is_a_read_action_without_approval()
    {
        var (risk, reason) = RiskClassifier.ClassifyFor("hardware.status", "this machine", new Dictionary<string, object?>());
        Assert.Equal("read", risk);
        Assert.Contains("hardware", reason);
        Assert.False(ApprovalBroker.NeedsApproval(risk));
    }

    [Fact]
    public void I_guide_names_hardware_status_and_alert_rule_only_when_i2_is_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("hardware.status", on);
        Assert.Contains("hardware alert message from System", on);
        Assert.Contains("never guess", on);

        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("I2")).Select(m => m.Content));
        Assert.DoesNotContain("hardware.status", off);
        Assert.DoesNotContain("hardware alert message", off);
        Assert.Contains("browser.open_tab", off); // base tools stay
    }

    [Fact]
    public void I_verifier_role_may_read_hardware_status()
    {
        Assert.True(AgentRoster.PermissionsFor(AgentRoles.Verifier).Allows("hardware.status"));
        Assert.True(AgentRoster.PermissionsFor(AgentRoles.Chef).Allows("hardware.status"));
        Assert.False(AgentRoster.PermissionsFor(AgentRoles.Comms).Allows("hardware.status"));
    }

    [Fact]
    public async Task I_hardware_alert_reaches_chef_and_chef_answers()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("i2-alert"));
        var harness = new TaskHarness(new NoopGateway(), new AutoApprovePolicy());
        var brain = new ScriptedBrain();
        var spoke = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags());
        system.UserFacing += text => { if (text.StartsWith("Alert received:")) spoke.TrySetResult(text); };

        Assert.False(system.NotifyChef("hardware.alert", "  "));
        Assert.True(system.NotifyChef("hardware.alert", "CPU load is 96.0% (warning limit 90 or higher)."));

        string answer = await spoke.Task.WaitAsync(TimeSpan.FromSeconds(10));
        Assert.Contains("CPU load is 96.0%", answer);
        var context = brain.ChefContexts.ToArray();
        Assert.NotEmpty(context);
        var alert = Assert.Single(context.SelectMany(c => c.Inbox), m => m.Kind == "hardware.alert");
        Assert.Equal("System", alert.From);
        Assert.Equal("Chef", alert.To);
        Assert.Contains("CPU load", alert.Payload.GetProperty("text").GetString());
        Assert.Equal("hardware.alert", alert.Payload.GetProperty("kind").GetString());
    }

    [Fact]
    public void I_hardware_alert_text_stays_inside_the_prompt_as_system_data()
    {
        var message = new AgentMessage
        {
            From = "System", To = "Chef", Kind = "hardware.alert",
            Payload = JsonSerializer.SerializeToElement(new Dictionary<string, object?> { ["text"] = "GPU is 93.0 °C (critical limit 90 or higher)." }),
        };
        var context = new AgentTurnContext(
            new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
            null, null, null, false, new[] { message }, Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());
        string prompt = string.Join("\n", LlmAgentBrain.BuildMessages(context, Flags()).Select(m => m.Content));
        Assert.Contains("[hardware.alert] from System", prompt);
        Assert.Contains("GPU is 93.0 °C", prompt);
        Assert.Contains("hardware alert message from System is a real local reading", prompt);
    }
}
