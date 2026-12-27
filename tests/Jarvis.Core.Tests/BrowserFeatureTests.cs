using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group B host checks: tab worker leases (B1), security-check questions (B7), tool guide switches.</summary>
public class BrowserFeatureTests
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
            ["B1"] = true, ["B2"] = true, ["B3"] = true, ["B4"] = true, ["B5"] = true, ["B6"] = true, ["B7"] = true,
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static PlannedAction Click(string tab = "tab-1") => new()
    {
        Method = "browser.click", Target = "Send", Risk = "write",
        Args = new() { ["tab_id"] = tab, ["name"] = "Send" },
    };

    private static PlannedAction NonBrowser() => new()
    {
        Method = "memory.remember", Target = "note", Risk = "write",
        Args = new() { ["namespace"] = "shared", ["key"] = "note", ["content"] = "x" },
    };

    // ---------- B1: one worker per tab ----------

    [Fact]
    public async Task B1_harness_adds_the_worker_name_to_browser_actions_only()
    {
        var gateway = new TestGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags());

        await harness.ExecuteAsync(Click(), "Pilot");
        await harness.ExecuteAsync(NonBrowser(), "Pilot");

        var browserArgs = gateway.Executed[0].Args!;
        Assert.Equal("Pilot", browserArgs["worker"]);
        Assert.Equal("tab-1", browserArgs["tab_id"]);
        var memoryArgs = gateway.Executed[1].Args!;
        Assert.False(memoryArgs.ContainsKey("worker"));
    }

    [Fact]
    public async Task B1_worker_is_not_added_when_the_switch_is_off_and_an_existing_worker_is_kept()
    {
        var gateway = new TestGateway();
        var off = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags("B1"));
        await off.ExecuteAsync(Click(), "Pilot");
        Assert.False(gateway.Executed[0].Args!.ContainsKey("worker"));

        var planned = Click();
        planned.Args!["worker"] = "Relay";
        var on = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags());
        await on.ExecuteAsync(planned, "Pilot");
        Assert.Equal("Relay", gateway.Executed[1].Args!["worker"]);
    }

    [Fact]
    public async Task B1_tab_lease_is_held_during_the_action_and_tabs_do_not_block_each_other()
    {
        var leases = new LeaseManager();
        string? heldDuring = null;
        var gateway = new TestGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), leases: leases, features: Flags());
        gateway.Execute = action =>
        {
            heldDuring = leases.Holders.TryGetValue("browser:tab-1", out var holder) ? holder : null;
            return new ActionResult(true, "executed");
        };

        using var otherTab = await leases.AcquireAsync("browser:tab-2", "Other");
        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.True(outcome.Verified);
        Assert.Equal("Pilot", heldDuring);
        Assert.False(leases.Holders.ContainsKey("browser:tab-1")); // released after the action
        Assert.Equal("Other", leases.Holders["browser:tab-2"]);
    }

    // ---------- B7: CAPTCHA as a question, rate limit stops the ladder ----------

    [Fact]
    public async Task B7_security_check_asks_the_user_then_retries_once_after_it_is_solved()
    {
        int attempts = 0;
        var gateway = new TestGateway
        {
            Execute = _ => ++attempts == 1
                ? new ActionResult(false, "This page shows a security check (captcha).", default, "challenge_required")
                : new ActionResult(true, "Clicked Send"),
        };
        var broker = new UserPromptBroker();
        var seen = new List<UserPromptRequest>();
        broker.Requested += request =>
        {
            lock (seen) seen.Add(request);
            _ = Task.Run(async () => { await Task.Delay(20); broker.Resolve(request.Id, "done"); });
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), prompts: broker, features: Flags());

        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.True(outcome.Verified);
        Assert.Equal(2, attempts);
        var request = Assert.Single(seen);
        Assert.Equal("challenge", request.Kind);
        Assert.Contains("bypass", request.Message);
        Assert.Equal(0, broker.PendingCount);
    }

    [Fact]
    public async Task B7_security_check_without_an_answer_stops_without_another_method()
    {
        var gateway = new TestGateway
        {
            Execute = _ => new ActionResult(false, "This page shows a security check.", default, "challenge_required"),
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), prompts: new UserPromptBroker(), features: Flags());

        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.False(outcome.Verified);
        Assert.Equal("challenge_required", outcome.BlockCode);
        Assert.Single(gateway.Executed); // no dom_click or desktop click through the check
        Assert.Contains("security check", outcome.Detail);
    }

    [Fact]
    public async Task B7_switch_off_keeps_the_old_ladder_for_challenge_errors()
    {
        var gateway = new TestGateway
        {
            Execute = a => a.Method == "browser.click"
                ? new ActionResult(false, "security check", default, "challenge_required")
                : new ActionResult(true, "executed"),
            Verify = (a, _) => a.Method == "browser.dom_click" ? VerificationResult.Confirmed("ok") : VerificationResult.FailedResult("no"),
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags("B7"));

        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.True(outcome.Verified);
        Assert.Equal("browser.dom_click", outcome.Method);
        Assert.Equal(2, gateway.Executed.Count);
    }

    [Fact]
    public async Task B7_rate_limited_stops_instead_of_trying_other_methods()
    {
        var gateway = new TestGateway
        {
            Execute = _ => new ActionResult(false, "site asked JARVIS to slow down", default, "rate_limited"),
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy(), features: Flags());

        var outcome = await harness.ExecuteAsync(Click(), "Pilot");

        Assert.False(outcome.Verified);
        Assert.Equal("rate_limited", outcome.BlockCode);
        Assert.Single(gateway.Executed);
    }

    // ---------- tool guide follows switches ----------

    private static AgentTurnContext Context() => new(
        new AgentProfile("Pilot", AgentRoles.BrowserPilot, AgentRoster.InstructionsFor(AgentRoles.BrowserPilot)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<Jarvis.Core.Memory.MemoryEntry>(),
        Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    [Fact]
    public void Guide_names_new_browser_tools_only_when_their_switch_is_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(Context(), Flags()).Select(m => m.Content));
        foreach (string tool in new[] { "browser.claim_tab", "browser.open_window", "browser.hover", "browser.upload", "browser.extract_table", "browser.watch_add", "browser.target_plan" })
            Assert.Contains(tool, on);

        string off = string.Join("\n", LlmAgentBrain.BuildMessages(Context(), Flags("B1", "B2", "B3", "B4", "B5", "B6", "B7")).Select(m => m.Content));
        Assert.DoesNotContain("browser.claim_tab", off);
        Assert.DoesNotContain("browser.extract_table", off);
        Assert.DoesNotContain("browser.target_plan", off);
        Assert.Contains("browser.open_tab", off); // the base browser tools stay
    }
}
