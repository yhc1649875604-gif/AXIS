import AppKit
import CryptoKit
import Darwin
import Foundation

let fileLimit = 256 * 1024

struct ProjectError: Error {
    let code: String
    init(_ code: String) { self.code = code }
}

struct Identity: Codable, Equatable {
    let device: Int32
    let inode: String
    init(_ info: stat) {
        device = info.st_dev
        inode = String(info.st_ino)
    }
}

struct Command: Decodable {
    let operation: String
    let root: String
    let identity: Identity?
    let path: String?
    let expected: String?
    let expectedMode: UInt16?
    let expectedIdentity: String?
    let content: String?
    let mode: UInt16?
    let recursive: Bool?
    let query: String?
    let searchMode: String?
    let pattern: String?
}

struct Document: Encodable {
    let content: String
    let sha256: String
    let mode: UInt16
    let fileIdentity: String
}

struct Entry: Encodable {
    let path: String
    let kind: String
    let size: Int64
}

struct Response: Encodable {
    var identity: Identity? = nil
    var document: Document? = nil
    var entries: [Entry]? = nil
    var truncated: Bool? = nil
    var error: String? = nil
}

func checkedStat(_ fd: Int32) throws -> stat {
    var info = stat()
    guard fstat(fd, &info) == 0 else { throw ProjectError("storage_unavailable") }
    return info
}

func secureDirectory(at fd: Int32, name: String) throws -> Int32 {
    let child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
    guard child >= 0 else {
        if errno == EPERM || errno == EACCES { throw ProjectError("authorization_changed") }
        throw ProjectError(errno == ENOENT ? "not_found" : "unsafe_path")
    }
    return child
}

func rootDescriptor(_ path: String) throws -> Int32 {
    let components = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
    guard components.first == "", components.count > 2, path.utf8.count <= 4096,
          components.dropFirst().allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." && !$0.contains("\0") }) else {
        throw ProjectError("unsafe_path")
    }
    var directory = try secureDirectory(at: AT_FDCWD, name: "/")
    do {
        for component in components.dropFirst() {
            let next = try secureDirectory(at: directory, name: component)
            close(directory)
            directory = next
        }
        return directory
    } catch {
        close(directory)
        throw error
    }
}

func parts(_ path: String) throws -> [String] {
    let split = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
    let blocked: Set<String> = [".git", ".hg", ".svn", ".ssh", ".aws", ".gnupg", ".config", ".codex", ".npmrc", ".pypirc", ".netrc", "credentials.json", "secrets.json"]
    guard path.utf8.count <= 1024, split.count <= 16, split.allSatisfy({ part in
        let key = part.lowercased()
        return !part.isEmpty && part != "." && part != ".." && part.utf8.count <= 255
            && !part.hasSuffix(".") && !part.hasSuffix(" ") && !blocked.contains(key)
            && !key.hasPrefix(".env") && !key.hasPrefix(".axis-")
            && ![".pem", ".key", ".p12", ".pfx"].contains(where: { key.hasSuffix($0) })
            && !part.unicodeScalars.contains { $0.value < 32 || $0.value == 127 || $0 == "\\" || $0 == ":" }
    }) else { throw ProjectError("invalid_path") }
    return split
}

func parentDescriptor(_ root: Int32, device: dev_t, components: ArraySlice<String>) throws -> Int32 {
    var directory = dup(root)
    guard directory >= 0 else { throw ProjectError("storage_unavailable") }
    do {
        for component in components {
            let next = try secureDirectory(at: directory, name: component)
            close(directory)
            directory = next
            guard try checkedStat(directory).st_dev == device else { throw ProjectError("unsafe_path") }
        }
        return directory
    } catch {
        close(directory)
        throw error
    }
}

func digest(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

func sameVersion(_ first: stat, _ second: stat) -> Bool {
    Identity(first) == Identity(second) && first.st_size == second.st_size
        && first.st_mtimespec.tv_sec == second.st_mtimespec.tv_sec && first.st_mtimespec.tv_nsec == second.st_mtimespec.tv_nsec
        && first.st_ctimespec.tv_sec == second.st_ctimespec.tv_sec && first.st_ctimespec.tv_nsec == second.st_ctimespec.tv_nsec
}

func readable(_ info: stat, device: dev_t) -> Bool {
    (info.st_mode & S_IFMT) == S_IFREG && info.st_nlink == 1 && info.st_dev == device
}

func supportedAttributes(_ fd: Int32) -> Bool {
    let length = flistxattr(fd, nil, 0, 0)
    guard 0...256 ~= length else { return false }
    if length == 0 { return true }
    var names = [CChar](repeating: 0, count: length)
    guard flistxattr(fd, &names, length, 0) == length else { return false }
    return names.map { UInt8(bitPattern: $0) }.split(separator: 0).allSatisfy {
        String(bytes: $0, encoding: .utf8) == "com.apple.provenance"
    }
}

func document(at directory: Int32, name: String, device: dev_t, checkingWrite: Bool) throws -> (Document, stat)? {
    var entry = stat()
    guard fstatat(directory, name, &entry, AT_SYMLINK_NOFOLLOW) == 0 else {
        if errno == ENOENT { return nil }
        if errno == EPERM || errno == EACCES { throw ProjectError("authorization_changed") }
        throw ProjectError("storage_unavailable")
    }
    guard readable(entry, device: device) else { throw ProjectError("unsafe_file") }
    let fd = openat(directory, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    guard fd >= 0 else { throw ProjectError(errno == EPERM || errno == EACCES ? "authorization_changed" : "unsafe_file") }
    let opened = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? opened.close() }
    let info = try checkedStat(fd)
    guard readable(info, device: device), sameVersion(info, entry) else { throw ProjectError("content_conflict") }
    guard info.st_size <= fileLimit else { throw ProjectError("capacity_exceeded") }
    if checkingWrite {
        guard info.st_uid == geteuid(), info.st_gid == getegid(), info.st_flags == 0,
              info.st_mode & 0o7000 == 0, supportedAttributes(fd) else {
            throw ProjectError("unsupported_file_metadata")
        }
        if let acl = acl_get_fd_np(fd, ACL_TYPE_EXTENDED) {
            defer { acl_free(UnsafeMutableRawPointer(acl)) }
            var entry: acl_entry_t?
            guard acl_get_entry(acl, Int32(ACL_FIRST_ENTRY.rawValue), &entry) != 0 else { throw ProjectError("unsupported_file_metadata") }
        } else if errno != ENOENT {
            throw ProjectError("unsupported_file_metadata")
        }
    }
    let data = try opened.read(upToCount: fileLimit + 1) ?? Data()
    guard sameVersion(try checkedStat(fd), info), data.count == Int(info.st_size) else { throw ProjectError("content_conflict") }
    guard !data.contains(0), let text = String(data: data, encoding: .utf8) else { throw ProjectError("unsupported_file") }
    let identity = "\(info.st_dev):\(info.st_ino):\(info.st_birthtimespec.tv_sec):\(info.st_birthtimespec.tv_nsec)"
    return (Document(content: text, sha256: digest(data), mode: info.st_mode & 0o777, fileIdentity: identity), info)
}

func browse(_ root: Int32, device: dev_t, path: String, request: Command) throws -> Response {
    let components = path.isEmpty ? [] : try parts(path)
    let start = try parentDescriptor(root, device: device, components: components[...])
    defer { close(start) }
    var entries: [Entry] = []
    var visited = 0
    var scannedBytes: Int64 = 0
    var returnedBytes = 0
    var truncated = false
    let search = request.operation == "search"
    let needle = request.query ?? ""
    let pattern = request.pattern ?? "*"
    let byText = request.searchMode == "text"
    guard !search || (!needle.isEmpty && needle.utf8.count <= 1024 && pattern.utf8.count <= 255) else {
        throw ProjectError("invalid_operation")
    }

    func walk(_ fd: Int32, _ prefix: String, _ depth: Int) throws {
        let copy = dup(fd)
        guard copy >= 0 else { throw ProjectError("storage_unavailable") }
        guard let directory = fdopendir(copy) else {
            close(copy)
            throw ProjectError("storage_unavailable")
        }
        defer { closedir(directory) }
        while visited < 400 && entries.count < 40 && returnedBytes < 2100 {
            errno = 0
            guard let child = readdir(directory) else {
                if errno != 0 { throw ProjectError("storage_unavailable") }
                return
            }
            visited += 1
            let length = Int(child.pointee.d_namlen)
            let name = withUnsafeBytes(of: child.pointee.d_name) { String(bytes: $0.prefix(length), encoding: .utf8) }
            guard let name else { continue }
            let relative = prefix.isEmpty ? name : prefix + "/" + name
            guard (try? parts(relative)) != nil else { continue }
            var info = stat()
            guard fstatat(fd, name, &info, AT_SYMLINK_NOFOLLOW) == 0, info.st_dev == device else { continue }
            let folder = info.st_mode & S_IFMT == S_IFDIR
            guard folder || readable(info, device: device) else { continue }
            var include = !search
            if search && !folder && fnmatch(pattern, name, 0) == 0 {
                if byText && info.st_size <= fileLimit && scannedBytes + info.st_size <= 1024 * 1024 {
                    scannedBytes += info.st_size
                    include = (try? document(at: fd, name: name, device: device, checkingWrite: false)?.0.content.contains(needle)) ?? false
                } else if byText {
                    truncated = true
                } else {
                    include = name.localizedCaseInsensitiveContains(needle)
                }
            }
            if include {
                if returnedBytes + relative.utf8.count + 70 > 2100 {
                    truncated = true
                } else {
                    returnedBytes += relative.utf8.count + 70
                    entries.append(Entry(path: relative, kind: folder ? "directory" : "file", size: folder ? 0 : info.st_size))
                }
            }
            if folder && (search || request.recursive == true) {
                guard depth < 5 else { truncated = true; continue }
                guard let next = try? secureDirectory(at: fd, name: name) else { continue }
                defer { close(next) }
                if try Identity(checkedStat(next)) == Identity(info) { try walk(next, relative, depth + 1) }
            }
        }
        truncated = true
    }

    try walk(start, path, 0)
    return Response(entries: entries.sorted { $0.path < $1.path }, truncated: truncated)
}

func run(_ request: Command) throws -> Response {
    let root = try rootDescriptor(request.root)
    defer { close(root) }
    let rootInfo = try checkedStat(root)
    let identity = Identity(rootInfo)
    guard (rootInfo.st_mode & 0o022) == 0, rootInfo.st_uid == geteuid() else { throw ProjectError("unsafe_path") }
    if request.operation == "identify" { return Response(identity: identity) }
    guard request.identity == identity, let path = request.path else { throw ProjectError("authorization_changed") }
    if request.operation == "list" || request.operation == "search" {
        return try browse(root, device: rootInfo.st_dev, path: path, request: request)
    }
    let pathParts = try parts(path)
    let name = pathParts.last!
    let directory = try parentDescriptor(root, device: rootInfo.st_dev, components: pathParts.dropLast())
    defer { close(directory) }
    if request.operation == "read" {
        return Response(document: try document(at: directory, name: name, device: rootInfo.st_dev, checkingWrite: false)?.0)
    }
    guard request.operation == "write" || request.operation == "undo_create" else { throw ProjectError("invalid_operation") }
    let before = try document(at: directory, name: name, device: rootInfo.st_dev, checkingWrite: true)
    guard before?.0.sha256 == request.expected, before?.0.mode == request.expectedMode,
          before?.0.fileIdentity == request.expectedIdentity else { throw ProjectError("content_conflict") }

    func checkTarget() throws {
        let currentRoot = try rootDescriptor(request.root)
        defer { close(currentRoot) }
        guard try Identity(checkedStat(currentRoot)) == identity else { throw ProjectError("authorization_changed") }
        let currentParent = try parentDescriptor(currentRoot, device: rootInfo.st_dev, components: pathParts.dropLast())
        defer { close(currentParent) }
        guard try Identity(checkedStat(currentParent)) == Identity(checkedStat(directory)) else { throw ProjectError("unsafe_path") }
        let latest = try document(at: directory, name: name, device: rootInfo.st_dev, checkingWrite: true)
        guard latest?.0.sha256 == request.expected, latest?.0.mode == request.expectedMode else { throw ProjectError("content_conflict") }
        if let before, let latest, !sameVersion(before.1, latest.1) { throw ProjectError("content_conflict") }
    }

    if request.operation == "undo_create" {
        guard before != nil else { throw ProjectError("content_conflict") }
        try checkTarget()
        guard unlinkat(directory, name, 0) == 0, fsync(directory) == 0 else { throw ProjectError("result_unknown") }
        return Response()
    }

    guard let text = request.content, !text.contains("\0"), text.utf8.count <= fileLimit else { throw ProjectError("capacity_exceeded") }
    let bytes = Data(text.utf8)
    let mode = request.mode ?? before?.0.mode ?? 0o644
    guard mode & ~0o777 == 0 else { throw ProjectError("unsupported_file_metadata") }
    let draft = ".axis-" + UUID().uuidString.lowercased()
    let fd = openat(directory, draft, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
    guard fd >= 0 else { throw ProjectError("storage_unavailable") }
    let output = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer {
        try? output.close()
        _ = unlinkat(directory, draft, 0)
    }
    try output.write(contentsOf: bytes)
    guard fchmod(fd, mode) == 0, fsync(fd) == 0 else { throw ProjectError("storage_unavailable") }
    try checkTarget()
    let flags = before == nil ? UInt32(RENAME_EXCL) : 0
    guard renameatx_np(directory, draft, directory, name, flags) == 0 else {
        throw ProjectError(errno == EEXIST ? "content_conflict" : "result_unknown")
    }
    guard fsync(directory) == 0,
          let observed = try? document(at: directory, name: name, device: rootInfo.st_dev, checkingWrite: false),
          let written = try? checkedStat(fd), Identity(observed.1) == Identity(written),
          observed.0.sha256 == digest(bytes) else { throw ProjectError("result_unknown") }
    return Response(document: observed.0)
}

if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--open-html" {
    let workspace = NSWorkspace.shared
    let file = URL(fileURLWithPath: CommandLine.arguments[2])
    guard ["html", "htm"].contains(file.pathExtension.lowercased()), file.isFileURL,
          let browser = workspace.urlForApplication(toOpen: URL(string: "https://example.invalid/")!) else { exit(1) }
    workspace.open([file], withApplicationAt: browser, configuration: NSWorkspace.OpenConfiguration()) { application, error in
        exit(error == nil && application != nil ? 0 : 1)
    }
    RunLoop.main.run()
    exit(1)
}

let response: Response
do {
    let input = try FileHandle.standardInput.read(upToCount: 2 * 1024 * 1024 + 1) ?? Data()
    guard input.count <= 2 * 1024 * 1024 else { throw ProjectError("capacity_exceeded") }
    response = try run(JSONDecoder().decode(Command.self, from: input))
} catch let error as ProjectError {
    response = Response(error: error.code)
} catch {
    response = Response(error: "storage_unavailable")
}
try FileHandle.standardOutput.write(contentsOf: JSONEncoder().encode(response))
