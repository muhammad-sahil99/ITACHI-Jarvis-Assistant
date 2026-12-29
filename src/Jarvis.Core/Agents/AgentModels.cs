using System.Text.Json;
using Jarvis.Core.Actions;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Agents;

public static class AgentRoles
{
    public const string Chef = "chef";
    public const string Researcher = "researcher";
    public const string BrowserPilot = "browser_pilot";
    public const string DesktopOperator = "desktop_operator";
    public const string Comms = "comms";
    public const string MemoryKeeper = "memory_keeper";
    public const string Verifier = "verifier";
    public const string Coder = "coder";
    public const string TeamLeader = "team_leader";
    public const string Worker = "worker";
}

/// <summary>C2: what one role may do in one turn. Patterns end with ".*" or are exact tool names; "*" means all tools.</summary>
public sealed record AgentPermissions(IReadOnlyList<string> AllowedTools, int MaxActionsPerTurn, int MaxSecondsPerTurn, int MaxTokensPerTurn = 0)
{
    public bool Allows(string method)
    {
        string m = (method ?? "").Trim().ToLowerInvariant();
        foreach (string raw in AllowedTools)
        {
            string pattern = (raw ?? "").Trim().ToLowerInvariant();
            if (pattern.Length == 0) continue;
            if (pattern == "*") return true;
            if (pattern.EndsWith(".*", StringComparison.Ordinal))
            {
                if (m.StartsWith(pattern[..^1], StringComparison.Ordinal)) return true;
            }
            else if (m.Equals(pattern, StringComparison.Ordinal)) return true;
        }
        return false;
    }

    public static AgentPermissions Unlimited() => new(new[] { "*" }, int.MaxValue, int.MaxValue, 0);
}

public static class AgentRoster
{
    public static readonly (string Name, string Role)[] DefaultAgents =
    {
        ("Atlas", AgentRoles.Researcher), ("Pilot", AgentRoles.BrowserPilot), ("Operator", AgentRoles.DesktopOperator),
        ("Relay", AgentRoles.Comms), ("Scribe", AgentRoles.MemoryKeeper), ("Verifier", AgentRoles.Verifier),
    };

    public static readonly string[] Roles =
    {
        AgentRoles.Researcher, AgentRoles.BrowserPilot, AgentRoles.DesktopOperator, AgentRoles.Comms, AgentRoles.MemoryKeeper, AgentRoles.Verifier, AgentRoles.Coder,
    };

    /// <summary>C2: rank order. 1 is the highest (Chef).</summary>
    public static int RankLevel(string role) => role switch
    {
        AgentRoles.Chef => 1,
        AgentRoles.TeamLeader => 2,
        AgentRoles.Worker => 4,
        _ => 3,
    };

    public static string RankName(string role) => role switch
    {
        AgentRoles.Chef => "principal",
        AgentRoles.TeamLeader => "leader",
        AgentRoles.Worker => "worker",
        _ => "specialist",
    };

    /// <summary>C2: default tool permissions and turn limits for each role.</summary>
    public static AgentPermissions PermissionsFor(string role) => role switch
    {
        AgentRoles.Chef => new(new[] { "*" }, 12, 180, 0),
        AgentRoles.TeamLeader => new(new[] { "*" }, 12, 180, 0),
        AgentRoles.Researcher => new(new[] { "web.*", "browser.*", "file.read", "file.list", "file.search", "ai.vision", "memory.*", "skill.*" }, 10, 150, 0),
        AgentRoles.BrowserPilot => new(new[] { "browser.*", "desktop.*", "connector.*", "file.read", "file.search", "ai.vision", "memory.*", "skill.*" }, 10, 150, 0),
        AgentRoles.DesktopOperator => new(new[] { "desktop.*", "file.*", "terminal.*", "office.*", "ai.vision", "memory.*", "skill.*" }, 10, 150, 0),
        AgentRoles.Comms => new(new[] { "connector.*", "browser.*", "memory.*", "skill.*" }, 10, 150, 0),
        AgentRoles.MemoryKeeper => new(new[] { "memory.*", "file.read", "file.list", "file.search", "skill.*" }, 8, 120, 0),
        AgentRoles.Verifier => new(new[]
        {
            "browser.read", "browser.verify", "browser.list_tabs", "browser.screenshot", "desktop.observe", "desktop.list_windows", "desktop.uia_tree",
            "file.read", "file.list", "file.search", "web.search", "web.fetch", "hardware.status", "ai.vision", "memory.*", "skill.list",
        }, 8, 120, 0),
        AgentRoles.Coder => new(new[] { "file.*", "terminal.*", "web.*", "browser.open_tab", "browser.navigate", "browser.read", "browser.screenshot", "memory.*", "skill.*" }, 12, 180, 0),
        _ => new(new[] { "browser.*", "desktop.*", "file.*", "terminal.*", "web.*", "memory.*", "skill.*" }, 10, 150, 0),
    };

    public static string InstructionsFor(string role) => role switch
    {
        AgentRoles.Chef => "You are the Chef. You are the only agent that speaks to the user. Understand the request, answer quickly, and for big or parallel work form a team with a named leader. Inspect agents and use their verified results. Never claim success without a verified result.",
        AgentRoles.Researcher => "You find facts and pull out what matters. Use web.search and web.fetch for open public pages, and browser tools when a page needs login or clicks. Cite the source link or page title in every finding. Do not guess.",
        AgentRoles.BrowserPilot => "You operate web pages with browser tools. Work one verified action at a time. Read the page before clicking. Use expect checks that prove the result. If one method fails, the harness tries another; if all fail, ask a teammate for help.",
        AgentRoles.DesktopOperator => "You operate Windows apps in the worker desktop with desktop tools. Use the 0..1000 grid. After typing, check the window title with expect.title_contains. Never press buttons you cannot identify.",
        AgentRoles.Comms => "You handle messages, mail, chats and calls through connectors. Confirm who the message goes to and what it says. For sends, set risk to 'send'. For calls, set risk to 'call'. Never send twice after an unconfirmed result; ask the user.",
        AgentRoles.MemoryKeeper => "You keep shared memory clean. Save durable facts and preferences with memory.remember (explicit namespace, unique key). Do not store secrets. Use memory.forget when the user asks to forget something.",
        AgentRoles.Verifier => "You double-check results with an independent read. You do not repeat the action. Report only what the evidence shows.",
        AgentRoles.Coder => "You do file and coding work with file.* and terminal.* tools. Read a file before you edit it, keep changes small, use full paths, and prove the change by reading it back or running the project's own check. Report the exact check result.",
        AgentRoles.TeamLeader => "You lead a team. Split the goal into clear tasks, assign them to teammates without blocking, track their results, and send one final verified summary to Chef. Do not do all the work alone.",
        _ => "You are a careful teammate. Do the assigned work with verified actions, report blockers clearly, and ask teammates for help when needed.",
    };

    public static string DefaultNameForRole(string role)
    {
        foreach (var pair in DefaultAgents) if (pair.Role == role) return pair.Name;
        return role == AgentRoles.TeamLeader || role == AgentRoles.Chef ? "Chef" : "Worker";
    }

    public static string RoleForNewAgent(string name, string? role)
    {
        string r = (role ?? "").Trim().ToLowerInvariant();
        foreach (var pair in DefaultAgents) if (pair.Name.Equals(name, StringComparison.OrdinalIgnoreCase)) return pair.Role;
        return Roles.Contains(r) ? r : AgentRoles.Worker;
    }
}

public sealed record AgentProfile(string Name, string Role, string Instructions, string? TeamId = null, string? Leader = null, string? Goal = null);

public sealed class AgentMessage
{
    public string Id { get; set; } = Guid.NewGuid().ToString("N");
    public string From { get; set; } = "";
    public string To { get; set; } = "";
    public string Kind { get; set; } = "task.update";
    public string? TeamId { get; set; }
    public string? TaskId { get; set; }
    public string? ReplyTo { get; set; }
    public JsonElement Payload { get; set; }
    public DateTimeOffset SentAt { get; set; } = DateTimeOffset.UtcNow;
}

public sealed class OutgoingMessage
{
    public string To { get; set; } = "";
    public string Kind { get; set; } = "task.update";
    public object? Payload { get; set; }
    public string? TaskId { get; set; }
}

public sealed class Delegation
{
    public string To { get; set; } = "";
    public string Goal { get; set; } = "";
    public string? Title { get; set; }
    public string? TaskId { get; set; }
    /// <summary>C3: task ids or exact titles that must finish before this task starts.</summary>
    public List<string> DependsOn { get; set; } = new();
}

public sealed class TeamMemberPlan
{
    public string Name { get; set; } = "";
    public string Role { get; set; } = "";
    public string Instructions { get; set; } = "";
    public string Task { get; set; } = "";
}

public sealed class TeamPlan
{
    public string Goal { get; set; } = "";
    public string Leader { get; set; } = "";
    public List<TeamMemberPlan> Members { get; set; } = new();
}

public sealed class AgentDecision
{
    public string Say { get; set; } = "";
    public string Final { get; set; } = "";
    public string? AskUser { get; set; }
    public bool Done { get; set; }
    public List<PlannedAction> Actions { get; set; } = new();
    public List<OutgoingMessage> Messages { get; set; } = new();
    public List<Delegation> Delegations { get; set; } = new();
    public TeamPlan? FormTeam { get; set; }
}

public sealed record AgentSnapshot(string Name, string Role, string? TeamId, bool IsLeader, string State, bool IsBusy, string CurrentWork, string LastVerifiedResult, string WaitingOn, int FailedAttempts, string? Leader, DateTimeOffset UpdatedAt, string Rank = "");

public sealed record AgentTurnContext(AgentProfile Profile, string? TeamId, string? Leader, string? Goal, bool IsTeamLeader, IReadOnlyList<AgentMessage> Inbox, IReadOnlyList<MemoryEntry> Memories, IReadOnlyList<ShortTermEntry> RecentConversation, IReadOnlyList<string> Teammates, IReadOnlyList<EpisodicEntry>? Episodes = null);

public interface IAgentBrain
{
    Task<AgentDecision> DecideAsync(AgentTurnContext context, CancellationToken ct = default);
}

public enum TeamTaskStatus { Pending, InProgress, Done, Blocked }

public sealed class TeamTask
{
    public string Id { get; set; } = "";
    public string Title { get; set; } = "";
    public string AssignedTo { get; set; } = "";
    public string AssignedBy { get; set; } = "";
    public TeamTaskStatus Status { get; set; } = TeamTaskStatus.Pending;
    public string? Result { get; set; }
    /// <summary>C3: the assignment text, kept so a waiting task can be started after its dependencies.</summary>
    public string Goal { get; set; } = "";
    /// <summary>C3: ids of tasks that must be Done before this task starts.</summary>
    public List<string> DependsOn { get; set; } = new();
    public DateTimeOffset UpdatedAt { get; set; } = DateTimeOffset.UtcNow;
}

/// <summary>C3: dependency order for a task board, and cycle detection for new edges.</summary>
public static class TeamSchedule
{
    /// <summary>Returns the tasks in dependency order. Ties keep the original board order.</summary>
    public static List<TeamTask> Order(IReadOnlyList<TeamTask> tasks)
    {
        var remaining = tasks.ToList();
        var placed = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var ordered = new List<TeamTask>(remaining.Count);
        bool progress = true;
        while (remaining.Count > 0 && progress)
        {
            progress = false;
            foreach (var task in remaining.ToList())
            {
                bool ready = task.DependsOn.Count == 0 || task.DependsOn.All(dep => placed.Contains(dep));
                if (!ready) continue;
                ordered.Add(task);
                placed.Add(task.Id);
                remaining.Remove(task);
                progress = true;
            }
        }
        ordered.AddRange(remaining); // tasks in a cycle (rejected on insert): keep them visible at the end
        return ordered;
    }

    /// <summary>True when "taskId depends on dependsOn" would close a cycle on the board.</summary>
    public static bool WouldCycle(IReadOnlyList<TeamTask> tasks, string taskId, IEnumerable<string> dependsOn)
    {
        var byId = tasks.GroupBy(t => t.Id, StringComparer.OrdinalIgnoreCase)
            .ToDictionary(g => g.Key, g => g.First(), StringComparer.OrdinalIgnoreCase);
        var stack = new Stack<string>(dependsOn.Where(d => !string.IsNullOrWhiteSpace(d)));
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        while (stack.Count > 0)
        {
            string current = stack.Pop();
            if (current.Equals(taskId, StringComparison.OrdinalIgnoreCase)) return true;
            if (!seen.Add(current)) continue;
            if (!byId.TryGetValue(current, out var task)) continue;
            foreach (var dep in task.DependsOn) stack.Push(dep);
        }
        return false;
    }
}

public sealed class Team
{
    public string Id { get; init; } = "";
    public string Goal { get; init; } = "";
    public string Leader { get; init; } = "";
    public List<string> Members { get; init; } = new();
    public string Status { get; set; } = "active";
    public DateTimeOffset CreatedAt { get; init; } = DateTimeOffset.UtcNow;
    public List<TeamTask> Tasks { get; init; } = new();
    public object SyncRoot { get; } = new();
}
