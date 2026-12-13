using Microsoft.Win32.SafeHandles;
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

// The desktop main process owns grants, journalling and undo. This worker
// only opens, reads and atomically commits ordinary files on local NTFS.
static class ProjectFiles
{
    const int MaxFile = 256 * 1024;
    const uint Read = 0x80000000, Write = 0x40000000, Delete = 0x10000, Traverse = 0x20, ReadAttributes = 0x80;
    const uint ShareRead = 1, ShareWrite = 2, ShareDelete = 4, OpenExisting = 3;
    const uint NtOpen = 1, NtCreate = 2, Synchronize = 0x100000, DirectoryFile = 1, Synchronous = 0x20;
    const uint CaseInsensitive = 0x40, DontReparse = 0x1000;
    const uint DirectoryBit = 0x10, ReparsePoint = 0x400, Archive = 0x20, Normal = 0x80;
    const uint OpenReparse = 0x00200000, BackupSemantics = 0x02000000;
    const int FileStreamInfo = 7;
    const int FileDispositionInformation = 13, FileRenameInformationEx = 65;
    const uint RenameReplace = 0x1, RenamePosix = 0x2;
    const uint StorageGetHotplugInfo = 0x002d0c14, StorageQueryProperty = 0x002d1400;
    const int Bus1394 = 4, BusUsb = 7, BusSd = 12, BusMmc = 13;
    static readonly Encoding Utf8 = new UTF8Encoding(false, true);
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 2 * 1024 * 1024 };
    static readonly Regex Special = new Regex(@"^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
    static readonly HashSet<string> ProtectedNames = new HashSet<string>(new[] {
        ".git", ".hg", ".svn", ".ssh", ".aws", ".gnupg", ".config", ".codex", ".npmrc", ".pypirc", ".netrc", "credentials.json", "secrets.json"
    }, StringComparer.OrdinalIgnoreCase);
    static readonly Environment.SpecialFolder[] ProtectedFolders = {
        Environment.SpecialFolder.Windows, Environment.SpecialFolder.ProgramFiles, Environment.SpecialFolder.ProgramFilesX86,
        Environment.SpecialFolder.CommonApplicationData, Environment.SpecialFolder.ApplicationData, Environment.SpecialFolder.LocalApplicationData
    };

    sealed class Rejected : Exception { public Rejected(string code) : base(code) { } }
    public sealed class Identity { public uint device { get; set; } public string inode { get; set; } }
    public sealed class Request
    {
        public string operation { get; set; }
        public string root { get; set; }
        public Identity identity { get; set; }
        public string path { get; set; }
        public string expected { get; set; }
        public string expectedIdentity { get; set; }
        public string content { get; set; }
        public bool recursive { get; set; }
        public string query { get; set; }
        public string searchMode { get; set; }
        public string pattern { get; set; }
    }
    sealed class Document
    {
        public string content { get; set; }
        public string sha256 { get; set; }
        // Windows files are restricted to the normal/archive attribute set.
        public int mode => 420;
        public string fileIdentity { get; set; }
    }
    [StructLayout(LayoutKind.Sequential)]
    struct FileInfo
    {
        public uint attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME created, accessed, written;
        public uint volume, sizeHigh, sizeLow, links, indexHigh, indexLow;
        public string Index => $"{indexHigh:x8}{indexLow:x8}";
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr attributes, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInfo info);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path, uint size, uint flags);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int type, byte[] data, uint size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool DeviceIoControl(SafeFileHandle device, uint code, byte[] input, uint inputSize,
        byte[] output, uint outputSize, out uint returned, IntPtr overlapped);

    [StructLayout(LayoutKind.Sequential)]
    struct UnicodeString { public ushort Length, MaximumLength; public IntPtr Buffer; }
    [StructLayout(LayoutKind.Sequential)]
    struct ObjectAttributes
    {
        public int Length;
        public IntPtr RootDirectory, ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor, SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct IoStatus { public IntPtr Status, Information; }
    [DllImport("ntdll.dll")]
    static extern int NtCreateFile(out SafeFileHandle handle, uint access, ref ObjectAttributes attributes,
        out IoStatus status, IntPtr allocation, uint fileAttributes, uint sharing, uint disposition, uint options,
        IntPtr extendedAttributes, uint extendedAttributesLength);
    [DllImport("ntdll.dll")]
    static extern int NtSetInformationFile(SafeFileHandle file, out IoStatus status,
        byte[] data, uint length, int informationClass);
    [DllImport("ntdll.dll")]
    static extern uint RtlNtStatusToDosError(int status);

    static SafeFileHandle OpenChild(SafeFileHandle parent, string name, uint access, uint sharing,
        bool optional = false, bool directory = false, bool create = false)
    {
        var buffer = Marshal.StringToHGlobalUni(name);
        var descriptor = Marshal.AllocHGlobal(Marshal.SizeOf<UnicodeString>());
        try {
            var length = checked((ushort)(name.Length * 2));
            Marshal.StructureToPtr(new UnicodeString { Buffer = buffer, Length = length, MaximumLength = (ushort)(length + 2) }, descriptor, false);
            var attributes = new ObjectAttributes {
                Length = Marshal.SizeOf<ObjectAttributes>(), RootDirectory = parent.DangerousGetHandle(),
                ObjectName = descriptor, Attributes = CaseInsensitive | DontReparse,
            };
            int status = NtCreateFile(out var file, access | Synchronize, ref attributes, out _, IntPtr.Zero,
                Normal, sharing, create ? NtCreate : NtOpen, Synchronous | (directory ? DirectoryFile : 0), IntPtr.Zero, 0);
            if (status >= 0 && !file.IsInvalid) return file;
            file?.Dispose();
            uint error = RtlNtStatusToDosError(status);
            if (error == 2 || error == 3) {
                if (optional) return null;
                throw new Rejected("not_found");
            }
            throw new Rejected(error == 32 || error == 33 || error == 80 || error == 183 ? "content_conflict" : "unsafe_path");
        } finally {
            Marshal.FreeHGlobal(descriptor);
            Marshal.FreeHGlobal(buffer);
        }
    }

    static void RequireCanonicalPath(SafeFileHandle file, string path)
    {
        var canonical = new StringBuilder(260);
        uint length = GetFinalPathNameByHandleW(file, canonical, (uint)canonical.Capacity, 0);
        if (length == 0 || length >= canonical.Capacity ||
            !string.Equals(canonical.ToString(), @"\\?\" + path, StringComparison.OrdinalIgnoreCase))
            throw new Rejected("unsafe_path");
    }

    static FileInfo Inspect(SafeFileHandle file)
    {
        if (!GetFileInformationByHandle(file, out var info)) throw new Rejected("storage_unavailable");
        return info;
    }

    static bool OrdinaryName(string name, bool projectPath)
    {
        return name.Length > 0 && name.Length <= 120 && name != "." && name != ".." &&
            !name.EndsWith(".") && !name.EndsWith(" ") && !Special.IsMatch(name) &&
            name.All(c => c >= 32 && c != 127 && "\\/:?*\"<>|~".IndexOf(c) < 0) &&
            (!projectPath || (!ProtectedNames.Contains(name) && !name.StartsWith(".env", StringComparison.OrdinalIgnoreCase) &&
             !name.StartsWith(".axis-", StringComparison.OrdinalIgnoreCase) &&
             !new[] { ".pem", ".key", ".p12", ".pfx" }.Any(suffix => name.EndsWith(suffix, StringComparison.OrdinalIgnoreCase))));
    }

    static string[] Parts(string path)
    {
        var parts = (path ?? "").Split('/');
        if (parts.Length > 16 || !parts.All(part => OrdinaryName(part, true))) throw new Rejected("invalid_path");
        return parts;
    }

    static bool IsProtectedRoot(string path, string top)
    {
        var comparison = StringComparison.OrdinalIgnoreCase;
        if (string.Equals(top, "System Volume Information", comparison) ||
            string.Equals(top, "$Recycle.Bin", comparison)) return true;
        return ProtectedFolders.Any(folder => {
            var target = Environment.GetFolderPath(folder, Environment.SpecialFolderOption.DoNotVerify).TrimEnd('\\');
            return target.Length != 0 && (string.Equals(path, target, comparison) ||
                path.StartsWith(target + "\\", comparison) || target.StartsWith(path + "\\", comparison));
        });
    }

    static bool IsFixedDevice(string driveRoot)
    {
        // Windows can report USB disks as fixed media. Query only the selected volume's device.
        using (var device = CreateFileW(@"\\.\" + driveRoot.Substring(0, 2), 0, ShareRead | ShareWrite | ShareDelete,
            IntPtr.Zero, OpenExisting, 0, IntPtr.Zero)) {
            var hotplug = new byte[8];
            if (device.IsInvalid ||
                !DeviceIoControl(device, StorageGetHotplugInfo, null, 0, hotplug, (uint)hotplug.Length, out var bytes, IntPtr.Zero) ||
                bytes < hotplug.Length || hotplug[4] != 0 || hotplug[5] != 0 || hotplug[6] != 0) return false;
            var query = new byte[12]; // StorageDeviceProperty and PropertyStandardQuery
            var descriptor = new byte[4096];
            if (!DeviceIoControl(device, StorageQueryProperty, query, (uint)query.Length, descriptor, (uint)descriptor.Length,
                out bytes, IntPtr.Zero) || bytes < 36 || descriptor[10] != 0) return false;
            var bus = BitConverter.ToInt32(descriptor, 28);
            return bus > 0 && bus != Bus1394 && bus != BusUsb && bus != BusSd && bus != BusMmc;
        }
    }

    sealed class Directories : IDisposable
    {
        readonly List<SafeFileHandle> handles = new List<SafeFileHandle>();
        public string Path { get; private set; }
        public FileInfo Info { get; private set; }
        public SafeFileHandle Handle { get; private set; }

        public Directories(string path)
        {
            if (path == null || path.Length <= 3 || path.Length > 230 || !Regex.IsMatch(path, @"^[a-zA-Z]:\\")) throw new Rejected("unsafe_path");
            Path = path.Substring(0, 3);
            var drive = new DriveInfo(Path);
            if (drive.DriveType != DriveType.Fixed || drive.DriveFormat != "NTFS" || !IsFixedDevice(Path)) throw new Rejected("unsafe_path");
            var names = path.Substring(3).Split('\\');
            if (IsProtectedRoot(path, names[0])) throw new Rejected("unsafe_path");
            try {
                Handle = CreateFileW(Path, Traverse | ReadAttributes, ShareRead | ShareWrite | ShareDelete,
                    IntPtr.Zero, OpenExisting, OpenReparse | BackupSemantics, IntPtr.Zero);
                handles.Add(Handle);
                if (Handle.IsInvalid) throw new Rejected("unsafe_path");
                Info = Inspect(Handle);
                Descend(names, true);
            } catch { Dispose(); throw; }
        }

        public Directories(Directories root, IEnumerable<string> names)
        {
            Path = root.Path;
            Info = root.Info;
            Handle = root.Handle;
            try { Descend(names, true); } catch { Dispose(); throw; }
        }

        void Descend(IEnumerable<string> names, bool projectPath)
        {
            uint volume = Info.volume;
            foreach (var name in names) {
                if (!OrdinaryName(name, projectPath)) throw new Rejected("unsafe_path");
                Path = System.IO.Path.Combine(Path, name);
                if (Path.Length > 230) throw new Rejected("unsafe_path");
                Handle = OpenChild(Handle, name, Traverse | ReadAttributes, ShareRead | ShareWrite, directory: true);
                handles.Add(Handle);
                Info = Inspect(Handle);
                RequireCanonicalPath(Handle, Path);
                if ((Info.attributes & (DirectoryBit | ReparsePoint)) != DirectoryBit || Info.volume != volume)
                    throw new Rejected("unsafe_path");
                var caseSensitive = new byte[4];
                if (GetFileInformationByHandleEx(Handle, 23, caseSensitive, 4) && BitConverter.ToUInt32(caseSensitive, 0) != 0)
                    throw new Rejected("unsafe_path");
            }
        }

        public void Dispose()
        {
            for (int i = handles.Count - 1; i >= 0; --i) handles[i].Dispose();
        }
    }

    static void CheckFile(SafeFileHandle handle, uint volume)
    {
        var info = Inspect(handle);
        if (info.volume != volume || info.links != 1 || (info.attributes & ~(Archive | Normal)) != 0)
            throw new Rejected("unsafe_file");
        if (info.sizeHigh != 0 || info.sizeLow > MaxFile) throw new Rejected("capacity_exceeded");
        // Require exactly the unnamed NTFS data stream. Replacement must not drop ADS.
        var streams = new byte[4096];
        if (!GetFileInformationByHandleEx(handle, FileStreamInfo, streams, (uint)streams.Length) ||
            BitConverter.ToInt32(streams, 0) != 0 || BitConverter.ToInt32(streams, 4) != 14 ||
            Encoding.Unicode.GetString(streams, 24, 14) != "::$DATA") throw new Rejected("unsafe_file");
    }

    static Document ReadDocument(SafeFileHandle handle, uint volume)
    {
        CheckFile(handle, volume);
        var info = Inspect(handle);
        using (var borrowed = new SafeFileHandle(handle.DangerousGetHandle(), false))
        using (var file = new FileStream(borrowed, FileAccess.Read))
        using (var hash = SHA256.Create()) {
            var bytes = new byte[info.sizeLow];
            int offset = 0;
            while (offset < bytes.Length) {
                int read = file.Read(bytes, offset, bytes.Length - offset);
                if (read == 0) throw new Rejected("content_conflict");
                offset += read;
            }
            if (Array.IndexOf(bytes, (byte)0) >= 0) throw new Rejected("unsafe_file");
            return new Document { content = Utf8.GetString(bytes), sha256 = Hex(hash.ComputeHash(bytes)), fileIdentity = info.Index };
        }
    }

    static string Hex(byte[] bytes) => BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();

    static void CommitRename(SafeFileHandle source, SafeFileHandle directory, string name, bool replace)
    {
        // FILE_RENAME_INFORMATION on x64. The native entry point takes a
        // single leaf relative to the already verified parent handle.
        var leaf = Encoding.Unicode.GetBytes(name);
        var buffer = new byte[24 + leaf.Length];
        Array.Copy(BitConverter.GetBytes(replace ? RenameReplace | RenamePosix : 0u), buffer, 4);
        Array.Copy(BitConverter.GetBytes(directory.DangerousGetHandle().ToInt64()), 0, buffer, 8, 8);
        Array.Copy(BitConverter.GetBytes(leaf.Length), 0, buffer, 16, 4);
        Array.Copy(leaf, 0, buffer, 20, leaf.Length);
        int status = NtSetInformationFile(source, out _, buffer, (uint)buffer.Length, FileRenameInformationEx);
        if (status != 0) {
            uint error = RtlNtStatusToDosError(status);
            if (error == 2 || error == 3 || error == 5 || error == 32 || error == 33 || error == 80 || error == 183)
                throw new Rejected("content_conflict");
            throw new Rejected("result_unknown");
        }
    }

    static bool MarkForDeletion(SafeFileHandle file)
    {
        // FILE_DISPOSITION_INFORMATION contains a single native BOOLEAN.
        return NtSetInformationFile(file, out _, new byte[] { 1 }, 1, FileDispositionInformation) == 0;
    }

    static object FileOperation(Request request, Directories root)
    {
        var parts = Parts(request.path);
        using (var parent = new Directories(root, parts.Take(parts.Length - 1))) {
            string name = parts.Last(), path = System.IO.Path.Combine(parent.Path, name);
            bool undo = request.operation == "undo_create";
            bool reading = request.operation == "read";
            using (var original = OpenChild(parent.Handle, name, undo ? Read | Delete : Read, ShareRead, optional: true)) {
                if (original != null) RequireCanonicalPath(original, path);
                var current = original == null ? null : ReadDocument(original, root.Info.volume);
                if (reading) return new { document = current };
                if (request.expected != current?.sha256 ||
                    (current != null && request.expectedIdentity != current.fileIdentity)) throw new Rejected("content_conflict");
                if (undo) {
                    if (original == null) throw new Rejected("content_conflict");
                    if (!MarkForDeletion(original)) throw new Rejected("result_unknown");
                    return new { };
                }
                var content = Utf8.GetBytes(request.content ?? throw new Rejected("invalid_operation"));
                if (content.Length > MaxFile || Array.IndexOf(content, (byte)0) >= 0) throw new Rejected("capacity_exceeded");
                var draft = ".axis-" + Guid.NewGuid().ToString("N");
                // Hold the same exclusive handle from creation through rename or cleanup.
                using (var staged = OpenChild(parent.Handle, draft, Read | Write | Delete, 0, create: true)) {
                    bool committed = false;
                    try {
                        using (var borrowed = new SafeFileHandle(staged.DangerousGetHandle(), false))
                        using (var stream = new FileStream(borrowed, FileAccess.ReadWrite)) {
                            if (original != null) {
                                const AccessControlSections sections = AccessControlSections.Access | AccessControlSections.Owner | AccessControlSections.Group;
                                using (var source = new SafeFileHandle(original.DangerousGetHandle(), false))
                                using (var originalStream = new FileStream(source, FileAccess.Read)) {
                                    if (stream.GetAccessControl().GetSecurityDescriptorSddlForm(sections) !=
                                        originalStream.GetAccessControl().GetSecurityDescriptorSddlForm(sections))
                                        throw new Rejected("unsafe_file");
                                }
                            }
                            stream.Write(content, 0, content.Length);
                            stream.Flush(true);
                        }
                        RequireCanonicalPath(staged, System.IO.Path.Combine(parent.Path, draft));
                        CheckFile(staged, root.Info.volume);
                        Document replacement;
                        using (var hash = SHA256.Create())
                            replacement = new Document { content = request.content, sha256 = Hex(hash.ComputeHash(content)), fileIdentity = Inspect(staged).Index };
                        if (original == null) {
                            CommitRename(staged, parent.Handle, name, replace: false);
                        } else {
                            // Keep the target pinned through draft preparation, then
                            // allow delete sharing only during the commit. Both opens
                            // deny write sharing. Recheck the target after the handoff.
                            using (var target = OpenChild(parent.Handle, name, Read, ShareRead | ShareDelete, optional: true)) {
                                if (target == null) throw new Rejected("content_conflict");
                                RequireCanonicalPath(target, path);
                                var latest = ReadDocument(target, root.Info.volume);
                                if (latest.fileIdentity != current.fileIdentity || latest.sha256 != current.sha256)
                                    throw new Rejected("content_conflict");
                                original.Dispose();
                                RequireCanonicalPath(target, path);
                                CommitRename(staged, parent.Handle, name, replace: true);
                            }
                        }
                        committed = true;
                        return new { document = replacement };
                    } finally {
                        if (!committed && !MarkForDeletion(staged))
                            throw new Rejected("result_unknown");
                    }
                }
            }
        }
    }

    static object Browse(Request request, Directories root)
    {
        var requested = string.IsNullOrEmpty(request.path) ? "" : string.Join("/", Parts(request.path));
        var entries = new List<object>();
        bool search = request.operation == "search", truncated = false;
        if (search && string.IsNullOrEmpty(request.query)) throw new Rejected("invalid_operation");
        var filter = new Regex("^" + Regex.Escape(request.pattern ?? "*").Replace("\\*", ".*").Replace("\\?", ".") + "$", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        int visited = 0, textBytes = 0, returnedBytes = 0;
        void Scan(string relative, int depth)
        {
            using (var directory = new Directories(root, relative == "" ? Array.Empty<string>() : Parts(relative))) {
                foreach (var candidate in Directory.EnumerateFileSystemEntries(directory.Path)) {
                    if (++visited > 400 || entries.Count == 40 || textBytes > 2 * MaxFile) { truncated = true; return; }
                    var name = System.IO.Path.GetFileName(candidate);
                    if (!OrdinaryName(name, true)) continue;
                    var path = relative == "" ? name : relative + "/" + name;
                    try {
                        bool folder;
                        using (var handle = OpenChild(directory.Handle, name, ReadAttributes, ShareRead | ShareWrite)) {
                            RequireCanonicalPath(handle, candidate);
                            var info = Inspect(handle);
                            if (info.volume != root.Info.volume || (info.attributes & ReparsePoint) != 0) continue;
                            folder = (info.attributes & DirectoryBit) != 0;
                            if (!folder && (info.links != 1 || (info.attributes & ~(Archive | Normal)) != 0)) continue;
                            bool match = !search || filter.IsMatch(name) && name.IndexOf(request.query, StringComparison.OrdinalIgnoreCase) >= 0;
                            if (search && request.searchMode == "text") {
                                match = false;
                                if (!folder && filter.IsMatch(name) && info.sizeHigh == 0 && info.sizeLow <= MaxFile) {
                                    using (var file = OpenChild(directory.Handle, name, Read, ShareRead)) {
                                        textBytes += (int)info.sizeLow;
                                        match = ReadDocument(file, root.Info.volume).content.IndexOf(request.query, StringComparison.Ordinal) >= 0;
                                    }
                                }
                            }
                            if (match && (!folder || !search)) {
                                returnedBytes += Utf8.GetByteCount(path) + 70;
                                if (returnedBytes > 2100) { truncated = true; return; }
                                entries.Add(new { path, kind = folder ? "directory" : "file", size = folder ? 0 : (long)info.sizeHigh << 32 | info.sizeLow });
                            }
                            if (folder && (search || request.recursive) && depth < 5) Scan(path, depth + 1);
                        }
                    } catch (Rejected) { } catch (DecoderFallbackException) { }
                    if (truncated) return;
                }
            }
        }
        Scan(requested, requested.Count(c => c == '/'));
        return new { entries, truncated };
    }

    static object Run(Request request)
    {
        using (var root = new Directories(request.root)) {
            var identity = new Identity { device = root.Info.volume, inode = root.Info.Index };
            if (request.operation == "identify") return new { identity };
            if (request.identity == null || identity.device != request.identity.device || identity.inode != request.identity.inode)
                throw new Rejected("authorization_changed");
            switch (request.operation) {
                case "read": case "write": case "undo_create": return FileOperation(request, root);
                case "list": case "search": return Browse(request, root);
                default: throw new Rejected("invalid_operation");
            }
        }
    }

    static void Main()
    {
        Console.InputEncoding = Utf8;
        Console.OutputEncoding = Utf8;
        object response;
        try {
            var buffer = new char[2 * 1024 * 1024];
            int count = Console.In.ReadBlock(buffer, 0, buffer.Length);
            if (count >= buffer.Length) throw new Rejected("capacity_exceeded");
            response = Run(Json.Deserialize<Request>(new string(buffer, 0, count)));
        } catch (Rejected rejected) { response = new { error = rejected.Message }; }
        catch (DecoderFallbackException) { response = new { error = "unsafe_file" }; }
        catch (Exception e) when (e is IOException || e is ArgumentException || e is UnauthorizedAccessException || e is Win32Exception || e is InvalidOperationException) {
            response = new { error = "storage_unavailable" };
        }
        Console.Write(Json.Serialize(response));
    }
}
