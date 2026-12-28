using System.Text.Json;
using Jarvis.Core.Actions;

namespace Jarvis.Core.Agents;

public sealed class PermissionError : Exception
{
    public PermissionError(string message) : base(message) { }
}

/// <summary>
/// F4: a permission change is a security event of its own. It builds a "confirm" action,
/// so the approval card is shown and, with no UI listening, the change is refused.
/// </summary>
public static class PermissionGuard
{
    public static PlannedAction BuildChange(string role, AgentPermissions before, AgentPermissions after) => new()
    {
        Method = "permission.change",
        Target = role,
        Risk = "confirm",
        Args = new Dictionary<string, object?>
        {
            ["role"] = role,
            ["allowed_tools"] = after.AllowedTools,
            ["max_actions"] = after.MaxActionsPerTurn,
            ["max_seconds"] = after.MaxSecondsPerTurn,
            ["max_tokens"] = after.MaxTokensPerTurn,
            ["added_tools"] = AddedTools(before, after),
            ["widens"] = Widens(before, after),
        },
    };

    public static IReadOnlyList<string> AddedTools(AgentPermissions before, AgentPermissions after) =>
        after.AllowedTools.Where(tool => !before.Allows(tool)).ToList();

    public static bool Widens(AgentPermissions before, AgentPermissions after) =>
        AddedTools(before, after).Count > 0
        || after.MaxActionsPerTurn > before.MaxActionsPerTurn
        || after.MaxSecondsPerTurn > before.MaxSecondsPerTurn
        || (before.MaxTokensPerTurn > 0 && (after.MaxTokensPerTurn == 0 || after.MaxTokensPerTurn > before.MaxTokensPerTurn));

    /// <summary>Asks for approval, then stores the change. Returns false when refused or when no UI answers.</summary>
    public static async Task<bool> ConfirmAsync(RolePermissionStore store, string role, AgentPermissions after, IApprovalPolicy approvals, string requester = "User", CancellationToken ct = default)
    {
        var before = store.Effective(role);
        var change = BuildChange(role, before, after);
        bool approved = await approvals.ApproveAsync(change, requester, ct).ConfigureAwait(false);
        if (approved) store.Set(role, after);
        return approved;
    }
}

/// <summary>F4: role permission overrides saved in permissions.json (0600 on Unix by the caller's temp file move).</summary>
public sealed class RolePermissionStore
{
    private readonly string _path;
    private readonly object _sync = new();
    private readonly Dictionary<string, AgentPermissions> _overrides = new(StringComparer.OrdinalIgnoreCase);

    public RolePermissionStore(string path)
    {
        _path = path;
        Load();
    }

    public string Path => _path;

    private void Load()
    {
        lock (_sync)
        {
            _overrides.Clear();
            if (!File.Exists(_path)) return;
            try
            {
                using var doc = JsonDocument.Parse(File.ReadAllText(_path));
                if (doc.RootElement.ValueKind != JsonValueKind.Object || !doc.RootElement.TryGetProperty("roles", out var roles) || roles.ValueKind != JsonValueKind.Object) return;
                foreach (var role in roles.EnumerateObject())
                {
                    if (role.Value.ValueKind != JsonValueKind.Object) continue;
                    var tools = new List<string>();
                    if (role.Value.TryGetProperty("allowed_tools", out var arr) && arr.ValueKind == JsonValueKind.Array)
                        foreach (var t in arr.EnumerateArray()) if (t.ValueKind == JsonValueKind.String) tools.Add(t.GetString() ?? "");
                    int actions = Int(role.Value, "max_actions", 10);
                    int seconds = Int(role.Value, "max_seconds", 150);
                    int tokens = Int(role.Value, "max_tokens", 0);
                    var perms = new AgentPermissions(tools, actions, seconds, tokens);
                    Validate(role.Name, perms);
                    _overrides[role.Name] = perms;
                }
            }
            catch (Exception e) when (e is JsonException or IOException or PermissionError)
            {
                _overrides.Clear(); // a bad file never grants anything; defaults apply
            }
        }
    }

    private static int Int(JsonElement obj, string name, int fallback)
    {
        if (obj.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.Number && v.TryGetInt32(out var n)) return n;
        return fallback;
    }

    public IReadOnlyDictionary<string, AgentPermissions> Overrides
    {
        get { lock (_sync) return new Dictionary<string, AgentPermissions>(_overrides, StringComparer.OrdinalIgnoreCase); }
    }

    public AgentPermissions Effective(string role) => EffectiveFor(role);

    public AgentPermissions EffectiveFor(string role)
    {
        lock (_sync)
        {
            if (_overrides.TryGetValue(role ?? "", out var saved)) return saved;
        }
        return AgentRoster.PermissionsFor(role ?? "");
    }

    private static void Validate(string role, AgentPermissions perms)
    {
        if (!AgentRoster.Roles.Contains(role, StringComparer.OrdinalIgnoreCase) && !role.Equals(AgentRoles.TeamLeader, StringComparison.OrdinalIgnoreCase) && !role.Equals(AgentRoles.Worker, StringComparison.OrdinalIgnoreCase))
            throw new PermissionError($"Unknown role: {role}");
        if (perms.AllowedTools.Count == 0) throw new PermissionError("A role needs at least one allowed tool pattern.");
        foreach (string raw in perms.AllowedTools)
        {
            string tool = (raw ?? "").Trim().ToLowerInvariant();
            if (tool == "*") continue;
            string body = tool.EndsWith(".*", StringComparison.Ordinal) ? tool[..^2] : tool;
            bool valid = body.Length > 1 && body[0] != '.' && body[^1] != '.' && body.All(ch => char.IsLetterOrDigit(ch) || ch is '.' or '_' or '*');
            if (!valid) throw new PermissionError($"Invalid tool pattern: {raw}");
        }
        if (perms.MaxActionsPerTurn < 1) throw new PermissionError("max_actions must be at least 1.");
        if (perms.MaxSecondsPerTurn < 1) throw new PermissionError("max_seconds must be at least 1.");
        if (perms.MaxTokensPerTurn < 0) throw new PermissionError("max_tokens cannot be negative.");
    }

    public void Set(string role, AgentPermissions permissions)
    {
        string key = (role ?? "").Trim().ToLowerInvariant();
        Validate(key, permissions);
        lock (_sync)
        {
            _overrides[key] = permissions;
            SaveLocked();
        }
    }

    public bool Reset(string role)
    {
        lock (_sync)
        {
            bool removed = _overrides.Remove((role ?? "").Trim());
            if (removed) SaveLocked();
            return removed;
        }
    }

    private void SaveLocked()
    {
        string? dir = System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(_path));
        if (!string.IsNullOrWhiteSpace(dir)) Directory.CreateDirectory(dir);
        var roles = new Dictionary<string, object>();
        foreach (var pair in _overrides)
        {
            roles[pair.Key] = new Dictionary<string, object>
            {
                ["allowed_tools"] = pair.Value.AllowedTools,
                ["max_actions"] = pair.Value.MaxActionsPerTurn,
                ["max_seconds"] = pair.Value.MaxSecondsPerTurn,
                ["max_tokens"] = pair.Value.MaxTokensPerTurn,
            };
        }
        string json = JsonSerializer.Serialize(new { version = 1, roles }, Bridge.BridgeClient.Json);
        string tmp = _path + ".tmp-" + Guid.NewGuid().ToString("N")[..8];
        File.WriteAllText(tmp, json);
        try
        {
            if (!OperatingSystem.IsWindows())
                File.SetUnixFileMode(tmp, UnixFileMode.UserRead | UnixFileMode.UserWrite);
        }
        catch { }
        File.Move(tmp, _path, true);
    }
}
