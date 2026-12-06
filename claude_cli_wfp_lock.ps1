<#
.SYNOPSIS
    Independent Windows Filtering Platform (WFP) fail-closed outbound lock for Claude Code CLI (`claude.exe`).
.DESCRIPTION
    Creates an independent WFP Provider & SubLayer (separate from ~/.claude-network-guard) that blocks ALL
    outbound IPv4/IPv6 network traffic from `claude.exe` EXCEPT TCP connections to `127.0.0.1:27894`.
    Does NOT touch or modify `~/.claude-network-guard` or any other application on the machine.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\claude_cli_wfp_lock.ps1 -Action plan
    powershell -ExecutionPolicy Bypass -File .\claude_cli_wfp_lock.ps1 -Action install
    powershell -ExecutionPolicy Bypass -File .\claude_cli_wfp_lock.ps1 -Action list
    powershell -ExecutionPolicy Bypass -File .\claude_cli_wfp_lock.ps1 -Action remove
#>
param(
    [ValidateSet("plan", "install", "list", "verify", "remove")]
    [string]$Action = "plan",
    [string]$ClaudeExe = "",
    [int]$GatewayPort = 27894
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$CsPath = Join-Path $ScriptDir "ClaudeCliWfpLock.cs"
$ExePath = Join-Path $ScriptDir "ClaudeCliWfpLock.exe"

if (-not $ClaudeExe) {
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin\claude.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\claude-code\claude.exe"),
        (Join-Path $env:USERPROFILE ".claude\local\claude.exe")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $ClaudeExe = $c; break }
    }
    if (-not $ClaudeExe) {
        $cmd = Get-Command claude.exe -ErrorAction SilentlyContinue
        if ($cmd) { $ClaudeExe = $cmd.Source }
    }
}

$CSharpSource = @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Web.Script.Serialization;

internal static class ClaudeCliWfpLock {
    const uint Persistent = 1, Disabled = 0x20, Block = 0x1001, MatchEqual = 0, MatchNotEqual = 10, ReadOnly = 1;
    const uint TypeUint8 = 1, TypeUint16 = 2, TypeUint32 = 3, TypeByteBlob = 12;
    const uint FilterNotFound = 0x80320003, ProviderNotFound = 0x80320005, SubLayerNotFound = 0x80320007;

    // Dedicated GUIDs strictly separate from ~/.claude-network-guard's production WFP provider
    static readonly Guid ProviderKey = new Guid("9b41e3c0-7a2e-4f19-a8d4-22c71f9d5a01");
    static readonly Guid SubLayerKey = new Guid("e4a2b710-3c8f-4e61-95d2-77b18c0e4f02");
    static readonly Guid ConnectV4 = new Guid("c38d57d1-05a7-4c33-904f-7fbceee60e82");
    static readonly Guid ConnectV6 = new Guid("4a72393b-319f-44bc-84c3-ba54dcb3b6b4");
    static readonly Guid AppId = new Guid("d78e1e87-8644-4ea5-9437-d809ecefc971");
    static readonly Guid RemoteAddress = new Guid("b235ae9a-1d64-49b8-a44c-5ff3d9095045");
    static readonly Guid RemotePort = new Guid("c35a604d-d22b-4e1a-91b4-68f674ee674b");
    static readonly Guid Protocol = new Guid("3971ef2b-623e-4f9a-8cb1-6e79b806b9a7");
    const string Label = "Claude Code CLI Network Lock";

    [StructLayout(LayoutKind.Sequential)] struct DisplayData { public IntPtr name, description; }
    [StructLayout(LayoutKind.Sequential)] struct ByteBlob { public uint size; public IntPtr data; }
    [StructLayout(LayoutKind.Explicit, Size=8)] struct ValueUnion {
        [FieldOffset(0)] public byte u8;
        [FieldOffset(0)] public ushort u16;
        [FieldOffset(0)] public uint u32;
        [FieldOffset(0)] public IntPtr ptr;
    }
    [StructLayout(LayoutKind.Sequential)] struct FwpValue { public uint type; public ValueUnion value; }
    [StructLayout(LayoutKind.Sequential)] struct Condition { public Guid fieldKey; public uint matchType; public FwpValue conditionValue; }
    [StructLayout(LayoutKind.Sequential)] struct Action { public uint type; public Guid filterType; }
    [StructLayout(LayoutKind.Explicit, Size=16)] struct ContextUnion {
        [FieldOffset(0)] public ulong rawContext;
        [FieldOffset(0)] public Guid providerContextKey;
    }
    [StructLayout(LayoutKind.Sequential)] struct Filter {
        public Guid filterKey;
        public DisplayData displayData;
        public uint flags;
        public IntPtr providerKey;
        public ByteBlob providerData;
        public Guid layerKey, subLayerKey;
        public FwpValue weight;
        public uint numFilterConditions;
        public IntPtr filterCondition;
        public Action action;
        public ContextUnion context;
        public IntPtr reserved;
        public ulong filterId;
        public FwpValue effectiveWeight;
    }
    [StructLayout(LayoutKind.Sequential)] struct Provider {
        public Guid providerKey; public DisplayData displayData; public uint flags;
        public ByteBlob providerData; public IntPtr serviceName;
    }
    [StructLayout(LayoutKind.Sequential)] struct SubLayer {
        public Guid subLayerKey; public DisplayData displayData; public uint flags;
        public IntPtr providerKey; public ByteBlob providerData; public ushort weight;
    }

    static class Native {
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmEngineOpen0(string serverName, uint authnService, IntPtr authIdentity, IntPtr session, out IntPtr engine);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmEngineClose0(IntPtr engine);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmTransactionBegin0(IntPtr engine, uint flags);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmTransactionCommit0(IntPtr engine);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmTransactionAbort0(IntPtr engine);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmProviderAdd0(IntPtr engine, ref Provider provider, IntPtr sd);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmProviderGetByKey0(IntPtr engine, ref Guid key, out IntPtr provider);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmProviderDeleteByKey0(IntPtr engine, ref Guid key);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmSubLayerAdd0(IntPtr engine, ref SubLayer subLayer, IntPtr sd);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmSubLayerGetByKey0(IntPtr engine, ref Guid key, out IntPtr subLayer);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmSubLayerDeleteByKey0(IntPtr engine, ref Guid key);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmFilterAdd0(IntPtr engine, ref Filter filter, IntPtr sd, out ulong id);
        [DllImport("fwpuclnt.dll", ExactSpelling=true)] internal static extern uint FwpmFilterGetByKey0(IntPtr engine, ref Guid key, out IntPtr filter);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmFilterDeleteByKey0(IntPtr engine, ref Guid key);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmFilterCreateEnumHandle0(IntPtr engine, IntPtr template, out IntPtr enumHandle);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmFilterEnum0(IntPtr engine, IntPtr enumHandle, uint requested, out IntPtr entries, out uint returned);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmFilterDestroyEnumHandle0(IntPtr engine, IntPtr enumHandle);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern uint FwpmGetAppIdFromFileName0([MarshalAs(UnmanagedType.LPWStr)] string fileName, out IntPtr appId);
        [DllImport("fwpuclnt.dll", ExactSpelling=true, CharSet=CharSet.Unicode)] internal static extern void FwpmFreeMemory0(ref IntPtr memory);
    }

    sealed class Arena : IDisposable {
        readonly List<IntPtr> allocs = new List<IntPtr>();
        public IntPtr Struct<T>(T value) { IntPtr p = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(T))); allocs.Add(p); Marshal.StructureToPtr(value, p, false); return p; }
        public IntPtr Text(string v) { IntPtr p = Marshal.StringToHGlobalUni(v); allocs.Add(p); return p; }
        public IntPtr Conditions(Condition[] items) {
            int sz = Marshal.SizeOf(typeof(Condition)); IntPtr p = Marshal.AllocHGlobal(sz * items.Length); allocs.Add(p);
            for (int i = 0; i < items.Length; i++) Marshal.StructureToPtr(items[i], IntPtr.Add(p, sz * i), false);
            return p;
        }
        public void Dispose() { foreach (IntPtr p in allocs) Marshal.FreeHGlobal(p); allocs.Clear(); }
    }

    sealed class Engine : IDisposable {
        public IntPtr Handle; public bool Tx;
        public Engine() { Check(Native.FwpmEngineOpen0(null, 10, IntPtr.Zero, IntPtr.Zero, out Handle), "FwpmEngineOpen0"); }
        public void Begin(uint flags = 0) { Check(Native.FwpmTransactionBegin0(Handle, flags), "FwpmTransactionBegin0"); Tx = true; }
        public void Commit() { Check(Native.FwpmTransactionCommit0(Handle), "FwpmTransactionCommit0"); Tx = false; }
        public void Dispose() {
            if (Handle != IntPtr.Zero) {
                if (Tx) Native.FwpmTransactionAbort0(Handle);
                Native.FwpmEngineClose0(Handle);
                Handle = IntPtr.Zero;
            }
        }
    }

    static void Check(uint rc, string op) { if (rc != 0) throw new InvalidOperationException(op + " failed: 0x" + rc.ToString("X8") + " (" + new Win32Exception(unchecked((int)rc)).Message + ")"); }
    static Condition PtrCond(Guid f, uint m, uint t, IntPtr v) { Condition c = new Condition(); c.fieldKey = f; c.matchType = m; c.conditionValue.type = t; c.conditionValue.value.ptr = v; return c; }
    static Condition NumCond(Guid f, uint m, uint t, uint v) { Condition c = new Condition(); c.fieldKey = f; c.matchType = m; c.conditionValue.type = t; c.conditionValue.value.u32 = v; return c; }
    static Guid StableKey(string scope, string suffix) {
        using (SHA256 sha = SHA256.Create()) { byte[] h = sha.ComputeHash(Encoding.UTF8.GetBytes(ProviderKey.ToString("D") + "|" + scope + "|" + suffix)); byte[] k = new byte[16]; Array.Copy(h, k, 16); return new Guid(k); }
    }

    static List<Filter> OwnedFilters(Engine engine) {
        List<Filter> owned = new List<Filter>(); IntPtr en = IntPtr.Zero;
        Check(Native.FwpmFilterCreateEnumHandle0(engine.Handle, IntPtr.Zero, out en), "FwpmFilterCreateEnumHandle0");
        try {
            while (true) {
                IntPtr entries = IntPtr.Zero; uint count = 0;
                try {
                    Check(Native.FwpmFilterEnum0(engine.Handle, en, 256, out entries, out count), "FwpmFilterEnum0");
                    for (uint i = 0; i < count; i++) {
                        IntPtr ptr = Marshal.ReadIntPtr(entries, checked((int)i * IntPtr.Size));
                        Filter f = (Filter)Marshal.PtrToStructure(ptr, typeof(Filter));
                        if (f.providerKey != IntPtr.Zero && (Guid)Marshal.PtrToStructure(f.providerKey, typeof(Guid)) == ProviderKey) owned.Add(f);
                    }
                } finally { if (entries != IntPtr.Zero) Native.FwpmFreeMemory0(ref entries); }
                if (count < 256) break;
            }
        } finally { if (en != IntPtr.Zero) Native.FwpmFilterDestroyEnumHandle0(engine.Handle, en); }
        return owned;
    }

    static object Describe(Engine engine, ushort port) {
        IntPtr ptr = IntPtr.Zero; Guid pk = ProviderKey; uint rc = Native.FwpmProviderGetByKey0(engine.Handle, ref pk, out ptr);
        bool present = rc == 0;
        if (present) Native.FwpmFreeMemory0(ref ptr);
        else if (rc != ProviderNotFound) Check(rc, "FwpmProviderGetByKey0");
        var owned = OwnedFilters(engine);
        return new { providerKey = ProviderKey, sublayerKey = SubLayerKey, providerPresent = present, gateway = "127.0.0.1:" + port + "/TCP", filterCount = owned.Count };
    }

    static bool ProviderMatches(IntPtr key) {
        return key != IntPtr.Zero && (Guid)Marshal.PtrToStructure(key, typeof(Guid)) == ProviderKey;
    }

    static bool ConditionsMatch(Condition actual, Condition expected) {
        if (actual.fieldKey != expected.fieldKey || actual.matchType != expected.matchType ||
            actual.conditionValue.type != expected.conditionValue.type) return false;

        var lhs = actual.conditionValue.value;
        var rhs = expected.conditionValue.value;
        switch (expected.conditionValue.type) {
            case TypeUint8: return lhs.u8 == rhs.u8;
            case TypeUint16: return lhs.u16 == rhs.u16;
            case TypeUint32: return lhs.u32 == rhs.u32;
            case TypeByteBlob:
                if (lhs.ptr == IntPtr.Zero || rhs.ptr == IntPtr.Zero) return false;
                var a = (ByteBlob)Marshal.PtrToStructure(lhs.ptr, typeof(ByteBlob));
                var b = (ByteBlob)Marshal.PtrToStructure(rhs.ptr, typeof(ByteBlob));
                if (a.size != b.size || a.data == IntPtr.Zero || b.data == IntPtr.Zero) return false;
                for (int i = 0; i < a.size; i++) {
                    if (Marshal.ReadByte(a.data, i) != Marshal.ReadByte(b.data, i)) return false;
                }
                return a.size > 0;
            default: return false;
        }
    }

    static bool VerifyFilter(Engine eng, string scope, string suffix, Guid layer, Condition[] expected) {
        Guid key = StableKey(scope, suffix);
        IntPtr ptr;
        uint rc = Native.FwpmFilterGetByKey0(eng.Handle, ref key, out ptr);
        if (rc == FilterNotFound) return false;
        Check(rc, "FwpmFilterGetByKey0(" + suffix + ")");
        try {
            Filter f = (Filter)Marshal.PtrToStructure(ptr, typeof(Filter));
            if (f.action.type != Block || f.layerKey != layer || f.subLayerKey != SubLayerKey ||
                !ProviderMatches(f.providerKey) || (f.flags & (Persistent | Disabled)) != Persistent ||
                f.numFilterConditions != expected.Length || f.filterCondition == IntPtr.Zero)
                return false;
            var remaining = new List<Condition>(expected);
            int size = Marshal.SizeOf(typeof(Condition));
            for (int i = 0; i < expected.Length; i++) {
                var condition = (Condition)Marshal.PtrToStructure(IntPtr.Add(f.filterCondition, size * i), typeof(Condition));
                int match = remaining.FindIndex(candidate => ConditionsMatch(condition, candidate));
                if (match < 0) return false;
                remaining.RemoveAt(match);
            }
            return true;
        } finally { Native.FwpmFreeMemory0(ref ptr); }
    }

    static object Verify(string full, ushort port) {
        IntPtr appBlob;
        Check(Native.FwpmGetAppIdFromFileName0(full, out appBlob), "FwpmGetAppIdFromFileName0");
        try {
            using (var eng = new Engine()) {
                eng.Begin(ReadOnly);
                IntPtr sublayer;
                Guid key = SubLayerKey;
                uint rc = Native.FwpmSubLayerGetByKey0(eng.Handle, ref key, out sublayer);
                bool hasSublayer = false;
                if (rc == 0) {
                    try {
                        var layer = (SubLayer)Marshal.PtrToStructure(sublayer, typeof(SubLayer));
                        hasSublayer = ProviderMatches(layer.providerKey) && (layer.flags & Persistent) != 0 && layer.weight == 0xEFF0;
                    } finally { Native.FwpmFreeMemory0(ref sublayer); }
                } else if (rc != SubLayerNotFound) Check(rc, "FwpmSubLayerGetByKey0");

                string scope = "app:" + full.ToLowerInvariant();
                Condition id = PtrCond(AppId, MatchEqual, TypeByteBlob, appBlob);
                var checks = new Dictionary<string, bool> {
                    { "v4Address", VerifyFilter(eng, scope, "v4-address-not-gateway", ConnectV4,
                        new[] { id, NumCond(RemoteAddress, MatchNotEqual, TypeUint32, 0x7F000001) }) },
                    { "v4Port", VerifyFilter(eng, scope, "v4-port-not-gateway", ConnectV4,
                        new[] { id, NumCond(RemotePort, MatchNotEqual, TypeUint16, port) }) },
                    { "v4Tcp", VerifyFilter(eng, scope, "v4-protocol-not-tcp", ConnectV4,
                        new[] { id, NumCond(Protocol, MatchNotEqual, TypeUint8, 6) }) },
                    { "v6Block", VerifyFilter(eng, scope, "v6-block-all", ConnectV6, new[] { id }) }
                };
                bool verified = hasSublayer;
                foreach (bool match in checks.Values) verified &= match;
                eng.Commit();
                return new { verified = verified, app = full, gateway = "127.0.0.1:" + port + "/TCP", checks = checks };
            }
        } finally { Native.FwpmFreeMemory0(ref appBlob); }
    }

    static void RequireAdmin() {
        WindowsPrincipal p = new WindowsPrincipal(WindowsIdentity.GetCurrent());
        if (!p.IsInRole(WindowsBuiltInRole.Administrator)) throw new UnauthorizedAccessException("Administrator privileges required for install/remove.");
    }

    static int Main(string[] args) {
        try {
            if (IntPtr.Size != 8) throw new PlatformNotSupportedException("x64 required.");
            if (args.Length == 0) { Console.WriteLine("Usage: ClaudeCliWfpLock plan|install|list|verify|remove [--app <claude.exe>] [--port 27894]"); return 2; }
            string cmd = args[0].ToLowerInvariant(), appPath = null; ushort port = 27894;
            for (int i = 1; i < args.Length; i++) {
                if (args[i] == "--app" && i + 1 < args.Length) appPath = args[++i];
                else if (args[i] == "--port" && i + 1 < args.Length) port = ushort.Parse(args[++i]);
            }
            var js = new JavaScriptSerializer();
            if (cmd == "list") {
                using (var eng = new Engine()) Console.WriteLine(js.Serialize(Describe(eng, port)));
                return 0;
            }
            if (cmd == "remove") {
                RequireAdmin();
                using (var eng = new Engine()) {
                    eng.Begin();
                    int removed = 0;
                    foreach (var f in OwnedFilters(eng)) { Guid k = f.filterKey; Check(Native.FwpmFilterDeleteByKey0(eng.Handle, ref k), "FwpmFilterDeleteByKey0"); removed++; }
                    Guid sl = SubLayerKey; uint rc1 = Native.FwpmSubLayerDeleteByKey0(eng.Handle, ref sl); if (rc1 != 0 && rc1 != SubLayerNotFound) Check(rc1, "FwpmSubLayerDeleteByKey0");
                    Guid pk = ProviderKey; uint rc2 = Native.FwpmProviderDeleteByKey0(eng.Handle, ref pk); if (rc2 != 0 && rc2 != ProviderNotFound) Check(rc2, "FwpmProviderDeleteByKey0");
                    eng.Commit();
                    Console.WriteLine(js.Serialize(new { command = "remove", removedFilterCount = removed, providerKey = ProviderKey }));
                }
                return 0;
            }
            if (cmd == "plan" || cmd == "install" || cmd == "verify") {
                if (string.IsNullOrEmpty(appPath)) throw new ArgumentException("--app <claude.exe> is required.");
                string full = Path.GetFullPath(appPath);
                if (!File.Exists(full) || !full.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)) throw new FileNotFoundException("claude.exe not found", full);
                if (cmd == "verify") {
                    if (!string.Equals(Path.GetFileName(full), "claude.exe", StringComparison.OrdinalIgnoreCase))
                        throw new ArgumentException("Expected the resolved claude.exe path.");
                    Console.WriteLine(js.Serialize(Verify(full, port)));
                    return 0;
                }
                if (cmd == "plan") {
                    Console.WriteLine(js.Serialize(new { command = "plan", mutated = false, app = full, gateway = "127.0.0.1:" + port + "/TCP", expectedFilterCount = 4, providerKey = ProviderKey }));
                    return 0;
                }
                RequireAdmin();
                IntPtr appBlob = IntPtr.Zero;
                Check(Native.FwpmGetAppIdFromFileName0(full, out appBlob), "FwpmGetAppIdFromFileName0");
                try {
                    using (var eng = new Engine()) using (var arena = new Arena()) {
                        eng.Begin();
                        IntPtr existing = IntPtr.Zero;
                        Guid pkInstall = ProviderKey;
                        if (Native.FwpmProviderGetByKey0(eng.Handle, ref pkInstall, out existing) == 0) Native.FwpmFreeMemory0(ref existing);
                        else {
                            Provider p = new Provider(); p.providerKey = ProviderKey; p.flags = Persistent; p.displayData.name = arena.Text(Label); p.displayData.description = arena.Text("Blocks all outbound traffic from claude.exe except TCP 127.0.0.1:" + port); p.serviceName = arena.Text("BFE");
                            Check(Native.FwpmProviderAdd0(eng.Handle, ref p, IntPtr.Zero), "FwpmProviderAdd0");
                        }
                        existing = IntPtr.Zero;
                        Guid slInstall = SubLayerKey;
                        if (Native.FwpmSubLayerGetByKey0(eng.Handle, ref slInstall, out existing) == 0) Native.FwpmFreeMemory0(ref existing);
                        else {
                            SubLayer sl = new SubLayer(); sl.subLayerKey = SubLayerKey; sl.flags = Persistent; sl.providerKey = arena.Struct(ProviderKey); sl.displayData.name = arena.Text(Label); sl.displayData.description = arena.Text("Claude Code CLI fail-closed gateway restriction."); sl.weight = 0xEFF0;
                            Check(Native.FwpmSubLayerAdd0(eng.Handle, ref sl, IntPtr.Zero), "FwpmSubLayerAdd0");
                        }
                        foreach (var f in OwnedFilters(eng)) { Guid k = f.filterKey; Check(Native.FwpmFilterDeleteByKey0(eng.Handle, ref k), "FwpmFilterDeleteByKey0"); }
                        Condition idCond = PtrCond(AppId, MatchEqual, TypeByteBlob, appBlob);
                        string scopeKey = "app:" + full.ToLowerInvariant();
                        Action<string, Guid, Condition[]> add = (suffix, layer, conds) => {
                            Filter f = new Filter(); f.filterKey = StableKey(scopeKey, suffix); f.flags = Persistent; f.providerKey = arena.Struct(ProviderKey); f.layerKey = layer; f.subLayerKey = SubLayerKey;
                            f.displayData.name = arena.Text(Label + " | " + full + " | " + suffix); f.displayData.description = arena.Text("Deny non-gateway outbound for claude.exe");
                            f.weight.type = TypeUint8; f.weight.value.u8 = 15; f.numFilterConditions = (uint)conds.Length; f.filterCondition = arena.Conditions(conds); f.action.type = Block;
                            ulong fid; Check(Native.FwpmFilterAdd0(eng.Handle, ref f, IntPtr.Zero, out fid), "FwpmFilterAdd0(" + suffix + ")");
                        };
                        add("v4-address-not-gateway", ConnectV4, new[] { idCond, NumCond(RemoteAddress, MatchNotEqual, TypeUint32, 0x7F000001) });
                        add("v4-port-not-gateway", ConnectV4, new[] { idCond, NumCond(RemotePort, MatchNotEqual, TypeUint16, port) });
                        add("v4-protocol-not-tcp", ConnectV4, new[] { idCond, NumCond(Protocol, MatchNotEqual, TypeUint8, 6) });
                        add("v6-block-all", ConnectV6, new[] { idCond });
                        eng.Commit();
                        Console.WriteLine(js.Serialize(Describe(eng, port)));
                    }
                } finally { if (appBlob != IntPtr.Zero) Native.FwpmFreeMemory0(ref appBlob); }
                return 0;
            }
            return 2;
        } catch (Exception ex) {
            Console.Error.WriteLine("ClaudeCliWfpLock: " + ex.Message);
            return 1;
        }
    }
}
'@

# Refresh the compiled helper when the embedded verifier changes. Only install/remove mutate WFP.
$buildMutex = New-Object System.Threading.Mutex($false, "Local\CodexAppBridgeClaudeWfpHelperBuild")
try {
    try { $acquired = $buildMutex.WaitOne(10000) }
    catch [System.Threading.AbandonedMutexException] { $acquired = $true }
    if (-not $acquired) { throw "Timed out waiting for the WFP helper build." }
    try {
        $sourceChanged = -not (Test-Path -LiteralPath $CsPath) -or [IO.File]::ReadAllText($CsPath) -cne $CSharpSource
        $exeOlder = (Test-Path -LiteralPath $ExePath) -and (Test-Path -LiteralPath $CsPath) -and
            (Get-Item -LiteralPath $ExePath).LastWriteTimeUtc -lt (Get-Item -LiteralPath $CsPath).LastWriteTimeUtc
        if ($sourceChanged -or $exeOlder -or -not (Test-Path -LiteralPath $ExePath)) {
            $csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
            if (-not (Test-Path -LiteralPath $csc)) { throw "x64 csc.exe not found at $csc" }
            [IO.File]::WriteAllText($CsPath, $CSharpSource, [Text.UTF8Encoding]::new($false))
            & $csc /nologo /platform:x64 /optimize+ /reference:System.Web.Extensions.dll /out:$ExePath $CsPath
            if ($LASTEXITCODE -ne 0) { throw "Failed to compile ClaudeCliWfpLock.exe" }
        }
    } finally { $buildMutex.ReleaseMutex() }
} finally { $buildMutex.Dispose() }

$exeArgs = @($Action, "--port", "$GatewayPort")
if ($Action -in @("plan", "install", "verify")) {
    if (-not $ClaudeExe -or -not (Test-Path $ClaudeExe)) {
        throw "未找到 claude.exe，请先安装原生 Claude Code CLI 或通过 -ClaudeExe 指定完整路径。"
    }
    $exeArgs += @("--app", $ClaudeExe)
}

function Write-WfpStateReceipt([string]$Act, [string]$AppPath, [int]$Port) {
    try {
        $stateDir = Join-Path $env:LOCALAPPDATA "codex-app-bridge"
        New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
        $stateFile = Join-Path $stateDir "claude_cli_wfp_state.json"
        if ($Act -eq "install") {
            @{
                installed = $true
                app = [System.IO.Path]::GetFullPath($AppPath)
                gateway = "127.0.0.1:$Port/TCP"
                filterCount = 4
                updatedAt = (Get-Date).ToString("o")
            } | ConvertTo-Json -Compress | Set-Content -Path $stateFile -Encoding UTF8
        } elseif ($Act -eq "remove") {
            @{
                installed = $false
                updatedAt = (Get-Date).ToString("o")
            } | ConvertTo-Json -Compress | Set-Content -Path $stateFile -Encoding UTF8
        }
    } catch {}
}

if ($Action -in @("install", "remove")) {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) {
        Write-Host "需要管理员权限写入 Windows WFP 防火墙规则，正在弹出 UAC 确认..." -ForegroundColor Yellow
        $argStr = ($exeArgs | ForEach-Object { if ($_ -match "\s") { "`"$_`"" } else { $_ } }) -join " "
        $p = Start-Process -FilePath $ExePath -ArgumentList $argStr -Verb RunAs -Wait -PassThru
        if ($p.ExitCode -ne 0) { throw "WFP $Action 失败（退出码 $($p.ExitCode)）" }
        Write-WfpStateReceipt $Action $ClaudeExe $GatewayPort
        exit 0
    }
}

& $ExePath @exeArgs
$rc = $LASTEXITCODE
if ($rc -eq 0 -and $Action -in @("install", "remove")) {
    Write-WfpStateReceipt $Action $ClaudeExe $GatewayPort
}
exit $rc
