/*
    KIO worker for Xbox 360 consoles speaking XBDM (xbdm://host/Drive/path).
    SPDX-License-Identifier: MIT

    Structured after the FTP and WebDAV workers: one persistent control
    connection per console, streamed transfers, no data kept in memory, and
    KIO error codes for everything the console can report.

    xbdm:/                 consoles found on the local network
    xbdm://host/           drives of one console (host is an IP, a DNS name or
                           the console's debug name)
    xbdm://host/HDD/a/b    HDD:\a\b
*/

#include <KIO/WorkerBase>
#include <KLocalizedString>

#include <QCoreApplication>
#include <QDateTime>
#include <QElapsedTimer>
#include <QFile>
#include <QFileInfo>
#include <QHostInfo>
#include <QMimeDatabase>
#include <QNetworkDatagram>
#include <QNetworkInterface>
#include <QRegularExpression>
#include <QSaveFile>
#include <QStandardPaths>
#include <QStringDecoder>
#include <QTcpSocket>
#include <QTemporaryFile>
#include <QUdpSocket>
#include <QUrl>
#include <QtEndian>

#include <fcntl.h>
#include <sys/stat.h>

using namespace KIO;

namespace
{
constexpr quint16 DefaultPort = 730;
constexpr qint64 ChunkSize = 64 * 1024;
constexpr int ConnectTimeoutMs = 20 * 1000;
constexpr int IoTimeoutMs = 60 * 1000; // a console busy with a large directory or a slow disk
constexpr quint64 MaxUpload = 0xFFFFC000ULL; // limit of the 32-bit LENGTH field, as enforced by the original client
constexpr qint64 FiletimeEpoch = 11644473600LL; // seconds between 1601-01-01 and 1970-01-01

// XBDM status codes. Kept in their own namespace: WorkerBase has an Ok of its own.
namespace Reply
{
enum Status {
    Ok = 200,
    Connected = 201,
    Multiline = 202,
    Binary = 203,
    SendBinary = 204,
    NotFound = 402,
    UnknownCommand = 407,
    AlreadyExists = 410,
    DirNotEmpty = 411,
    BadFilename = 412,
    CannotCreate = 413,
    AccessDenied = 414,
    DiskFull = 415,
};
}

struct Console {
    QString name;
    QHostAddress address;
};

struct Target {
    bool noHost = false; // xbdm:/
    QString drive; // "HDD", empty for the console root
    QString xpath; // "HDD:\dir\file", "HDD:\" for a drive, empty for the console root
    QString name; // last path component
    bool isRoot() const
    {
        return drive.isEmpty();
    }
    bool isDrive() const
    {
        return !drive.isEmpty() && xpath.endsWith(QLatin1String(":\\"));
    }
};

struct Attributes {
    QString name;
    quint64 size = 0;
    qint64 created = 0; // seconds since the Unix epoch, 0 if unknown
    qint64 modified = 0;
    bool isDir = false;
    bool readOnly = false;
};

QString decode(const QByteArray &raw)
{
    QStringDecoder utf8(QStringDecoder::Utf8, QStringDecoder::Flag::Stateless);
    QString s = utf8(raw);
    return utf8.hasError() ? QString::fromLatin1(raw) : s;
}

using Fields = QHash<QString, QString>;

// 'name="a b" sizelo=0x10 directory' -> {name: "a b", sizelo: "0x10", directory: ""}
Fields parseFields(const QString &line)
{
    static const QRegularExpression pair(QStringLiteral("(\\w+)(?:=(\"[^\"]*\"|\\S+))?"));
    Fields out;
    auto it = pair.globalMatch(line);
    while (it.hasNext()) {
        const auto m = it.next();
        QString value = m.captured(2);
        if (value.startsWith(QLatin1Char('"'))) {
            value = value.mid(1, value.size() - 2);
        } else {
            while (value.endsWith(QLatin1Char(','))) {
                value.chop(1);
            }
        }
        out.insert(m.captured(1).toLower(), value);
    }
    return out;
}

quint64 number(const Fields &f, const char *key)
{
    return f.value(QLatin1String(key)).toULongLong(nullptr, 0);
}

quint64 number64(const Fields &f, const char *hi, const char *lo)
{
    return (number(f, hi) << 32) | number(f, lo);
}

qint64 filetimeToUnix(quint64 ft)
{
    if (ft == 0) {
        return 0;
    }
    const qint64 secs = qint64(ft / 10000000ULL) - FiletimeEpoch;
    return secs > 0 ? secs : 0;
}

quint64 unixToFiletime(qint64 secs)
{
    return quint64(secs + FiletimeEpoch) * 10000000ULL;
}

Attributes attributesFromFields(const Fields &f)
{
    Attributes a;
    a.name = f.value(QStringLiteral("name"));
    a.size = number64(f, "sizehi", "sizelo");
    a.created = filetimeToUnix(number64(f, "createhi", "createlo"));
    a.modified = filetimeToUnix(number64(f, "changehi", "changelo"));
    a.isDir = f.contains(QStringLiteral("directory"));
    a.readOnly = f.contains(QStringLiteral("readonly"));
    return a;
}

// Virtual folders (the console list, a console's drive list) are read-only, so
// file managers do not offer to create or paste things there.
enum class Access { ReadOnly, Writable };

UDSEntry directoryEntry(const QString &name, const QString &icon = QString(), Access access = Access::Writable)
{
    UDSEntry e;
    e.fastInsert(UDSEntry::UDS_NAME, name);
    e.fastInsert(UDSEntry::UDS_FILE_TYPE, S_IFDIR);
    e.fastInsert(UDSEntry::UDS_ACCESS, access == Access::Writable ? 0755 : 0555);
    e.fastInsert(UDSEntry::UDS_MIME_TYPE, QStringLiteral("inode/directory"));
    if (!icon.isEmpty()) {
        e.fastInsert(UDSEntry::UDS_ICON_NAME, icon);
    }
    return e;
}

UDSEntry toEntry(const Attributes &a, const QString &name)
{
    if (a.isDir) {
        UDSEntry e = directoryEntry(name);
        if (a.modified) {
            e.fastInsert(UDSEntry::UDS_MODIFICATION_TIME, a.modified);
        }
        if (a.created) {
            e.fastInsert(UDSEntry::UDS_CREATION_TIME, a.created);
        }
        return e;
    }
    UDSEntry e;
    e.fastInsert(UDSEntry::UDS_NAME, name);
    e.fastInsert(UDSEntry::UDS_FILE_TYPE, S_IFREG);
    e.fastInsert(UDSEntry::UDS_ACCESS, a.readOnly ? 0444 : 0644);
    e.fastInsert(UDSEntry::UDS_SIZE, a.size);
    if (a.modified) {
        e.fastInsert(UDSEntry::UDS_MODIFICATION_TIME, a.modified);
    }
    if (a.created) {
        e.fastInsert(UDSEntry::UDS_CREATION_TIME, a.created);
    }
    return e;
}

quint16 discoveryPort()
{
    bool ok = false;
    const int port = qEnvironmentVariableIntValue("XENHOOD_DISCOVERY_PORT", &ok);
    return ok && port > 0 && port < 65536 ? quint16(port) : DefaultPort;
}

/*
    Console discovery, UDP port 730.
      request:  01 <len> <name>   look one console up by debug name
                03 00             every console answers
      reply:    02 <len> <name>
*/
QList<Console> discover(const QString &name, int timeoutMs)
{
    QList<Console> found;
    QUdpSocket sock;
    if (!sock.bind(QHostAddress(QHostAddress::AnyIPv4), 0)) {
        return found;
    }
    QByteArray packet;
    if (name.isEmpty()) {
        packet = QByteArray::fromHex("0300");
    } else {
        const QByteArray raw = name.toLatin1().left(255);
        packet.append(char(1));
        packet.append(char(raw.size()));
        packet.append(raw);
    }
    QList<QHostAddress> targets{QHostAddress(QHostAddress::Broadcast)};
    const auto interfaces = QNetworkInterface::allInterfaces();
    for (const QNetworkInterface &iface : interfaces) {
        const auto flags = iface.flags();
        if (!(flags & QNetworkInterface::IsUp) || !(flags & QNetworkInterface::CanBroadcast)) {
            continue;
        }
        const auto entries = iface.addressEntries();
        for (const QNetworkAddressEntry &entry : entries) {
            if (!entry.broadcast().isNull() && !targets.contains(entry.broadcast())) {
                targets.append(entry.broadcast());
            }
        }
    }
    if (qEnvironmentVariableIsSet("XENHOOD_DISCOVERY_PORT")) {
        targets.append(QHostAddress(QHostAddress::LocalHost)); // test consoles on this machine
    }
    const quint16 port = discoveryPort();

    QElapsedTimer timer;
    timer.start();
    qint64 nextSend = 0;
    while (timer.elapsed() < timeoutMs) {
        if (timer.elapsed() >= nextSend) {
            for (const QHostAddress &target : std::as_const(targets)) {
                sock.writeDatagram(packet, target, port);
            }
            nextSend = timer.elapsed() + 500;
        }
        const qint64 wait = qMin<qint64>(nextSend, timeoutMs) - timer.elapsed();
        if (!sock.hasPendingDatagrams() && !sock.waitForReadyRead(int(qMax<qint64>(wait, 1)))) {
            continue;
        }
        while (sock.hasPendingDatagrams()) {
            const QNetworkDatagram dgram = sock.receiveDatagram();
            const QByteArray data = dgram.data();
            if (data.size() < 2 || data.at(0) != 2 || quint8(data.at(1)) == 0xFF) {
                continue;
            }
            bool isV4 = false;
            const QHostAddress address(dgram.senderAddress().toIPv4Address(&isV4));
            if (!isV4) {
                continue;
            }
            const auto known = std::find_if(found.cbegin(), found.cend(), [&address](const Console &c) {
                return c.address == address;
            });
            if (known != found.cend()) {
                continue;
            }
            found.append({decode(data.mid(2, quint8(data.at(1)))), address});
            if (!name.isEmpty()) {
                return found;
            }
        }
    }
    return found;
}

/*
    Consoles added by hand, shared with the xenhood command:
    $XDG_CONFIG_HOME/xenhood/consoles.conf, one "name=address[:port]" per line.
*/
struct SavedConsole {
    QString name;
    QString address; // host or host:port
    QString host() const
    {
        return address.section(QLatin1Char(':'), 0, 0);
    }
};

QString savedConsolesPath()
{
    return QStandardPaths::writableLocation(QStandardPaths::GenericConfigLocation) + QStringLiteral("/xenhood/consoles.conf");
}

QList<SavedConsole> savedConsoles()
{
    QList<SavedConsole> out;
    QFile file(savedConsolesPath());
    if (!file.open(QIODevice::ReadOnly | QIODevice::Text)) {
        return out;
    }
    while (!file.atEnd()) {
        const QString line = QString::fromUtf8(file.readLine()).trimmed();
        const int eq = line.lastIndexOf(QLatin1Char('='));
        if (line.startsWith(QLatin1Char('#')) || eq <= 0) {
            continue;
        }
        const SavedConsole console{line.left(eq).trimmed(), line.mid(eq + 1).trimmed()};
        if (!console.name.isEmpty() && !console.address.isEmpty()) {
            out.append(console);
        }
    }
    return out;
}

bool writeSavedConsoles(const QList<SavedConsole> &consoles)
{
    QSaveFile file(savedConsolesPath());
    if (!file.open(QIODevice::WriteOnly | QIODevice::Text)) {
        return false;
    }
    for (const SavedConsole &console : consoles) {
        file.write(console.name.toUtf8() + '=' + console.address.toUtf8() + '\n');
    }
    return file.commit();
}

// The console used when none is named: $XDG_CONFIG_HOME/xenhood/default holds its address.
QString defaultConsoleHost()
{
    QFile file(QStandardPaths::writableLocation(QStandardPaths::GenericConfigLocation) + QStringLiteral("/xenhood/default"));
    if (!file.open(QIODevice::ReadOnly | QIODevice::Text)) {
        return QString();
    }
    return QString::fromUtf8(file.readAll()).trimmed().section(QLatin1Char(':'), 0, 0);
}

// A console's debug name, asked over a short-lived connection; empty if it does not answer.
QString consoleName(const QHostAddress &address)
{
    QTcpSocket socket;
    socket.connectToHost(address, discoveryPort());
    if (!socket.waitForConnected(2000)) {
        return QString();
    }
    QString name;
    for (int line = 0; line < 2; ++line) { // greeting, then the answer
        while (!socket.canReadLine()) {
            if (!socket.waitForReadyRead(2000)) {
                return QString();
            }
        }
        const QByteArray reply = socket.readLine().trimmed();
        if (line == 0) {
            socket.write("DBGNAME\r\n");
        } else if (reply.startsWith("200- ")) {
            name = decode(reply.mid(5)).trimmed();
        }
    }
    return name;
}

QString quoted(const QString &xpath)
{
    return QLatin1Char('"') + xpath + QLatin1Char('"');
}
}

class XbdmWorker : public WorkerBase
{
public:
    XbdmWorker(const QByteArray &pool, const QByteArray &app)
        : WorkerBase(QByteArrayLiteral("xbdm"), pool, app)
    {
    }
    ~XbdmWorker() override
    {
        disconnectNow();
    }

    void closeConnection() override
    {
        disconnectNow();
    }

    WorkerResult stat(const QUrl &url) override;
    WorkerResult listDir(const QUrl &url) override;
    WorkerResult mimetype(const QUrl &url) override;
    WorkerResult get(const QUrl &url) override;
    WorkerResult put(const QUrl &url, int permissions, JobFlags flags) override;
    WorkerResult copy(const QUrl &src, const QUrl &dest, int permissions, JobFlags flags) override;
    WorkerResult rename(const QUrl &src, const QUrl &dest, JobFlags flags) override;
    WorkerResult del(const QUrl &url, bool isFile) override;
    WorkerResult mkdir(const QUrl &url, int permissions) override;
    WorkerResult chmod(const QUrl &url, int permissions) override;
    WorkerResult setModificationTime(const QUrl &url, const QDateTime &mtime) override;
    WorkerResult fileSystemFreeSpace(const QUrl &url) override;

private:
    // connection
    void disconnectNow();
    WorkerResult ensureConnected();
    WorkerResult connectFor(const QUrl &url);
    bool readLine(QByteArray &line);
    bool readStatus(int &code, QString &text);
    bool readExact(char *buffer, qint64 size);
    bool flushWrites(qint64 keepBuffered = 0);
    WorkerResult broken() const;
    WorkerResult command(const QString &cmd, int &code, QString &text);
    WorkerResult simple(const QString &cmd, int fallbackError, const QString &subject);
    WorkerResult multiline(const QString &cmd, QStringList &lines, int &code);
    WorkerResult mapError(int code, const QString &text, int fallbackError, const QString &subject) const;

    // helpers
    WorkerResult resolve(const QUrl &url, Target &target, bool allowNoHost = false);
    WorkerResult attributes(const Target &target, Attributes &attr, bool &exists);
    WorkerResult requireAbsent(const Target &target, const QUrl &url, JobFlags flags, bool &existed);
    WorkerResult beginGet(const Target &target, const QUrl &url, quint32 &size);
    WorkerResult sendDevice(QIODevice &source, quint64 size, const Target &target, const QUrl &url, bool reportProgress);
    void removePartial(const Target &target);
    void applyModificationTime(const Target &target, qint64 mtime);
    WorkerResult copyFromLocal(const QUrl &src, const QUrl &dest, JobFlags flags);
    WorkerResult copyToLocal(const QUrl &src, const QUrl &dest, JobFlags flags);
    int ioTimeout() const
    {
        return IoTimeoutMs;
    }

    QTcpSocket m_socket;
    QString m_host;
    quint16 m_port = DefaultPort;
    bool m_reused = false; // the current command runs on a connection that sat idle
};

// ---------------------------------------------------------------- connection

void XbdmWorker::disconnectNow()
{
    if (m_socket.state() != QAbstractSocket::UnconnectedState) {
        m_socket.abort();
    }
}

WorkerResult XbdmWorker::broken() const
{
    return WorkerResult::fail(ERR_CONNECTION_BROKEN, m_host);
}

WorkerResult XbdmWorker::ensureConnected()
{
    if (m_socket.state() == QAbstractSocket::ConnectedState) {
        m_reused = true;
        return WorkerResult::pass();
    }
    m_socket.abort();
    m_reused = false;

    // An address is used as is. Anything else is first tried as a console debug
    // name, which is how the consoles are normally known, then handed to DNS.
    QHostAddress address;
    const QList<SavedConsole> saved = savedConsoles();
    const auto byName = std::find_if(saved.cbegin(), saved.cend(), [this](const SavedConsole &c) {
        return c.name.compare(m_host, Qt::CaseInsensitive) == 0;
    });
    if (byName != saved.cend() && address.setAddress(byName->host())) {
        // a console the user added under this name
    } else if (!address.setAddress(m_host)) {
        const QList<Console> named = discover(m_host, 1500);
        if (!named.isEmpty()) {
            address = named.first().address;
        } else {
            const QHostInfo info = QHostInfo::fromName(m_host);
            const auto addresses = info.addresses();
            for (const QHostAddress &candidate : addresses) {
                if (candidate.protocol() == QAbstractSocket::IPv4Protocol) {
                    address = candidate;
                    break;
                }
            }
            if (address.isNull()) {
                return WorkerResult::fail(ERR_UNKNOWN_HOST, m_host);
            }
        }
    }

    m_socket.connectToHost(address, m_port);
    if (!m_socket.waitForConnected(ConnectTimeoutMs)) {
        const int error = m_socket.error() == QAbstractSocket::SocketTimeoutError ? ERR_SERVER_TIMEOUT : ERR_CANNOT_CONNECT;
        m_socket.abort();
        return WorkerResult::fail(error, m_host);
    }
    m_socket.setSocketOption(QAbstractSocket::LowDelayOption, 1);
    m_socket.setSocketOption(QAbstractSocket::KeepAliveOption, 1);

    int code = 0;
    QString text;
    if (!readStatus(code, text) || code != Reply::Connected) {
        m_socket.abort();
        return WorkerResult::fail(ERR_CANNOT_CONNECT, m_host);
    }
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::connectFor(const QUrl &url)
{
    const QString host = url.host();
    quint16 port = quint16(url.port(DefaultPort));
    if (url.port() == -1) { // a console saved under this name may use its own port
        const QList<SavedConsole> saved = savedConsoles();
        for (const SavedConsole &console : saved) {
            const int savedPort = console.address.section(QLatin1Char(':'), 1, 1).toInt();
            if (savedPort > 0 && savedPort < 65536 && console.name.compare(host, Qt::CaseInsensitive) == 0) {
                port = quint16(savedPort);
            }
        }
    }
    if (host != m_host || port != m_port) {
        disconnectNow();
        m_host = host;
        m_port = port;
    }
    return ensureConnected();
}

bool XbdmWorker::readLine(QByteArray &line)
{
    while (!m_socket.canReadLine()) {
        if (m_socket.state() != QAbstractSocket::ConnectedState || !m_socket.waitForReadyRead(ioTimeout())) {
            return false;
        }
    }
    line = m_socket.readLine();
    while (line.endsWith('\n') || line.endsWith('\r')) {
        line.chop(1);
    }
    return true;
}

bool XbdmWorker::readStatus(int &code, QString &text)
{
    QByteArray line;
    if (!readLine(line) || line.size() < 4 || line.at(3) != '-') {
        return false;
    }
    bool ok = false;
    code = line.left(3).toInt(&ok);
    text = decode(line.mid(4)).trimmed();
    return ok;
}

bool XbdmWorker::readExact(char *buffer, qint64 size)
{
    qint64 done = 0;
    while (done < size) {
        if (m_socket.bytesAvailable() == 0 && !m_socket.waitForReadyRead(ioTimeout())) {
            return false;
        }
        const qint64 n = m_socket.read(buffer + done, size - done);
        if (n < 0) {
            return false;
        }
        done += n;
    }
    return true;
}

bool XbdmWorker::flushWrites(qint64 keepBuffered)
{
    while (m_socket.bytesToWrite() > keepBuffered) {
        if (!m_socket.waitForBytesWritten(ioTimeout())) {
            return false;
        }
    }
    return true;
}

WorkerResult XbdmWorker::command(const QString &cmd, int &code, QString &text)
{
    for (int attempt = 0; attempt < 2; ++attempt) {
        if (const WorkerResult r = ensureConnected(); !r.success()) {
            return r;
        }
        const bool reused = m_reused;
        m_socket.write(cmd.toUtf8() + "\r\n");
        if (flushWrites() && readStatus(code, text)) {
            return WorkerResult::pass();
        }
        disconnectNow();
        if (!reused) {
            break; // a fresh connection failed: do not repeat the command
        }
        // The console drops idle connections; this one was stale. Try once more.
    }
    return broken();
}

WorkerResult XbdmWorker::mapError(int code, const QString &text, int fallbackError, const QString &subject) const
{
    switch (code) {
    case Reply::NotFound:
        return WorkerResult::fail(ERR_DOES_NOT_EXIST, subject);
    case Reply::AlreadyExists:
        return WorkerResult::fail(fallbackError == ERR_CANNOT_MKDIR ? ERR_DIR_ALREADY_EXIST : ERR_FILE_ALREADY_EXIST, subject);
    case Reply::DirNotEmpty:
        return WorkerResult::fail(fallbackError, subject);
    case Reply::CannotCreate:
    case Reply::AccessDenied:
        return WorkerResult::fail(ERR_ACCESS_DENIED, subject);
    case Reply::DiskFull:
        return WorkerResult::fail(ERR_DISK_FULL, subject);
    case Reply::UnknownCommand:
        return WorkerResult::fail(ERR_UNSUPPORTED_ACTION, i18n("The console does not support this operation."));
    default:
        break;
    }
    if (fallbackError == ERR_WORKER_DEFINED) {
        return WorkerResult::fail(ERR_WORKER_DEFINED, i18n("The console reported an error for %1: %2", subject, text));
    }
    return WorkerResult::fail(fallbackError, subject);
}

WorkerResult XbdmWorker::simple(const QString &cmd, int fallbackError, const QString &subject)
{
    int code = 0;
    QString text;
    if (const WorkerResult r = command(cmd, code, text); !r.success()) {
        return r;
    }
    if (code == Reply::Ok) {
        return WorkerResult::pass();
    }
    if (code < 400) { // the console wants to send or receive data we did not ask for
        disconnectNow();
        return WorkerResult::fail(ERR_INTERNAL_SERVER, subject);
    }
    return mapError(code, text, fallbackError, subject);
}

// On success `code` is Multiline and `lines` is filled, or `code` is an error code.
WorkerResult XbdmWorker::multiline(const QString &cmd, QStringList &lines, int &code)
{
    QString text;
    if (const WorkerResult r = command(cmd, code, text); !r.success()) {
        return r;
    }
    if (code >= 400) {
        return WorkerResult::pass();
    }
    if (code != Reply::Multiline) {
        disconnectNow();
        return WorkerResult::fail(ERR_INTERNAL_SERVER, m_host);
    }
    QByteArray line;
    while (true) {
        if (!readLine(line)) {
            disconnectNow();
            return broken();
        }
        if (line == ".") {
            return WorkerResult::pass();
        }
        lines.append(decode(line));
    }
}

// ---------------------------------------------------------------- helpers

WorkerResult XbdmWorker::resolve(const QUrl &url, Target &target, bool allowNoHost)
{
    const QStringList parts = url.path().split(QLatin1Char('/'), Qt::SkipEmptyParts);
    for (const QString &part : parts) {
        if (part.contains(QLatin1Char('\\')) || part.contains(QLatin1Char('"')) || part.contains(QLatin1Char('\r')) || part.contains(QLatin1Char('\n'))) {
            return WorkerResult::fail(ERR_MALFORMED_URL, url.toDisplayString());
        }
    }
    if (url.host().isEmpty()) {
        target.noHost = true;
        if (!allowNoHost || !parts.isEmpty()) {
            if (parts.isEmpty()) {
                return WorkerResult::fail(ERR_UNSUPPORTED_ACTION, url.toDisplayString());
            }
            // xbdm:/Console/HDD -> xbdm://Console/HDD
            QUrl real;
            real.setScheme(QStringLiteral("xbdm"));
            real.setHost(parts.first());
            real.setPath(QLatin1Char('/') + parts.mid(1).join(QLatin1Char('/')));
            redirection(real);
            return WorkerResult::fail(ERR_NONE);
        }
        return WorkerResult::pass();
    }
    if (!parts.isEmpty()) {
        target.drive = parts.first();
        if (target.drive.endsWith(QLatin1Char(':'))) {
            target.drive.chop(1);
        }
        target.xpath = target.drive + QLatin1String(":\\") + parts.mid(1).join(QLatin1Char('\\'));
        target.name = parts.last();
    }
    return connectFor(url);
}

WorkerResult XbdmWorker::attributes(const Target &target, Attributes &attr, bool &exists)
{
    exists = false;
    QStringList lines;
    int code = 0;
    if (target.isDrive()) {
        if (const WorkerResult r = multiline(QStringLiteral("DRIVELIST"), lines, code); !r.success()) {
            return r;
        }
        for (const QString &line : std::as_const(lines)) {
            if (parseFields(line).value(QStringLiteral("drivename")).compare(target.drive, Qt::CaseInsensitive) == 0) {
                exists = true;
            }
        }
        attr.name = target.drive;
        attr.isDir = true;
        return WorkerResult::pass();
    }

    if (const WorkerResult r = multiline(QStringLiteral("GETFILEATTRIBUTES NAME=") + quoted(target.xpath), lines, code); !r.success()) {
        return r;
    }
    if (code == Reply::Multiline) {
        Fields all;
        for (const QString &line : std::as_const(lines)) {
            all.insert(parseFields(line));
        }
        attr = attributesFromFields(all);
        attr.name = target.name;
        exists = true;
        return WorkerResult::pass();
    }
    if (code != Reply::UnknownCommand) {
        return WorkerResult::pass(); // not found, or not reachable: treated as absent
    }

    // Consoles without GETFILEATTRIBUTES: look the entry up in its parent.
    const QString parent = target.xpath.left(target.xpath.lastIndexOf(QLatin1Char('\\')));
    lines.clear();
    const QString dir = parent.endsWith(QLatin1Char(':')) ? parent + QLatin1Char('\\') : parent;
    if (const WorkerResult r = multiline(QStringLiteral("DIRLIST NAME=") + quoted(dir), lines, code); !r.success()) {
        return r;
    }
    for (const QString &line : std::as_const(lines)) {
        const Attributes candidate = attributesFromFields(parseFields(line));
        if (candidate.name.compare(target.name, Qt::CaseInsensitive) == 0) {
            attr = candidate;
            exists = true;
            break;
        }
    }
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::requireAbsent(const Target &target, const QUrl &url, JobFlags flags, bool &existed)
{
    Attributes attr;
    if (const WorkerResult r = attributes(target, attr, existed); !r.success()) {
        return r;
    }
    if (existed && attr.isDir) {
        return WorkerResult::fail(ERR_DIR_ALREADY_EXIST, url.toDisplayString());
    }
    if (existed && !(flags & Overwrite)) {
        return WorkerResult::fail(ERR_FILE_ALREADY_EXIST, url.toDisplayString());
    }
    return WorkerResult::pass();
}

void XbdmWorker::applyModificationTime(const Target &target, qint64 mtime)
{
    if (mtime <= 0) {
        return;
    }
    const quint64 ft = unixToFiletime(mtime);
    const QString cmd = QStringLiteral("SETFILEATTRIBUTES NAME=%1 CREATEHI=0x%2 CREATELO=0x%3 CHANGEHI=0x%2 CHANGELO=0x%3")
                            .arg(quoted(target.xpath))
                            .arg(quint32(ft >> 32), 8, 16, QLatin1Char('0'))
                            .arg(quint32(ft & 0xFFFFFFFFULL), 8, 16, QLatin1Char('0'));
    (void)simple(cmd, ERR_CANNOT_SETTIME, target.xpath); // best effort
}

void XbdmWorker::removePartial(const Target &target)
{
    disconnectNow(); // the transfer left the connection in an unknown state
    (void)simple(QStringLiteral("DELETE NAME=") + quoted(target.xpath), ERR_CANNOT_DELETE_PARTIAL, target.xpath);
}

// ---------------------------------------------------------------- listing

WorkerResult XbdmWorker::stat(const QUrl &url)
{
    // A console's root needs no round trip: it is a folder whether or not the
    // console is switched on. Listing it is what reports an unreachable console.
    if (!url.host().isEmpty() && url.path().remove(QLatin1Char('/')).isEmpty()) {
        statEntry(directoryEntry(QStringLiteral("."), QStringLiteral("input-gaming"), Access::ReadOnly));
        return WorkerResult::pass();
    }
    Target target;
    if (const WorkerResult r = resolve(url, target, true); !r.success()) {
        return r;
    }
    if (target.noHost || target.isRoot()) {
        statEntry(directoryEntry(QStringLiteral("."), QStringLiteral("input-gaming"), Access::ReadOnly));
        return WorkerResult::pass();
    }
    Attributes attr;
    bool exists = false;
    if (const WorkerResult r = attributes(target, attr, exists); !r.success()) {
        return r;
    }
    if (!exists) {
        return WorkerResult::fail(ERR_DOES_NOT_EXIST, url.toDisplayString());
    }
    statEntry(target.isDrive() ? directoryEntry(target.drive, QStringLiteral("drive-harddisk")) : toEntry(attr, target.name));
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::listDir(const QUrl &url)
{
    Target target;
    if (const WorkerResult r = resolve(url, target, true); !r.success()) {
        return r;
    }

    if (target.noHost) { // consoles the user added, then the ones answering on the network
        QStringList used;
        QStringList listed;
        const QString preferred = defaultConsoleHost();
        const auto add = [this, &used, &preferred](QString name, const QString &address) {
            if (used.contains(name)) {
                name += QStringLiteral(" (%1)").arg(address);
            }
            used.append(name);
            UDSEntry e = directoryEntry(name, QStringLiteral("input-gaming"), Access::ReadOnly);
            e.fastInsert(UDSEntry::UDS_URL, QStringLiteral("xbdm://%1/").arg(address));
            e.fastInsert(UDSEntry::UDS_COMMENT, address);
            if (!preferred.isEmpty() && address.section(QLatin1Char(':'), 0, 0).compare(preferred, Qt::CaseInsensitive) == 0) {
                e.fastInsert(UDSEntry::UDS_ICON_OVERLAY_NAMES, QStringLiteral("emblem-favorite"));
            }
            listEntry(e);
        };
        const QList<SavedConsole> saved = savedConsoles();
        for (const SavedConsole &console : saved) {
            add(console.name, console.address);
            listed.append(console.host());
        }
        const QList<Console> consoles = discover(QString(), 1500);
        for (const Console &console : consoles) {
            const QString address = console.address.toString();
            if (!listed.contains(address)) {
                // Consoles answer the wildcard without their name: ask for it.
                const QString name = console.name.isEmpty() ? consoleName(console.address) : console.name;
                add(name.isEmpty() ? address : name, address);
            }
        }
        listEntry(directoryEntry(QStringLiteral("."), QString(), Access::ReadOnly));
        return WorkerResult::pass();
    }

    QStringList lines;
    int code = 0;
    if (target.isRoot()) {
        if (const WorkerResult r = multiline(QStringLiteral("DRIVELIST"), lines, code); !r.success()) {
            return r;
        }
        if (code != Reply::Multiline) {
            return mapError(code, QString(), ERR_CANNOT_ENTER_DIRECTORY, url.toDisplayString());
        }
        for (const QString &line : std::as_const(lines)) {
            const QString drive = parseFields(line).value(QStringLiteral("drivename"));
            if (!drive.isEmpty()) {
                listEntry(directoryEntry(drive, QStringLiteral("drive-harddisk")));
            }
        }
        listEntry(directoryEntry(QStringLiteral("."), QString(), Access::ReadOnly));
        return WorkerResult::pass();
    }

    if (const WorkerResult r = multiline(QStringLiteral("DIRLIST NAME=") + quoted(target.xpath), lines, code); !r.success()) {
        return r;
    }
    if (code == Reply::AccessDenied && !target.isDrive()) { // the console's answer for a missing directory too
        Attributes attr;
        bool exists = false;
        if (attributes(target, attr, exists).success() && !exists) {
            return WorkerResult::fail(ERR_DOES_NOT_EXIST, url.toDisplayString());
        }
    }
    if (code != Reply::Multiline) {
        return mapError(code, QString(), ERR_CANNOT_ENTER_DIRECTORY, url.toDisplayString());
    }
    for (const QString &line : std::as_const(lines)) {
        const Attributes attr = attributesFromFields(parseFields(line));
        if (!attr.name.isEmpty()) {
            listEntry(toEntry(attr, attr.name));
        }
    }
    listEntry(directoryEntry(QStringLiteral(".")));
    return WorkerResult::pass();
}

// Never download a file just to learn its type: the name has to do.
WorkerResult XbdmWorker::mimetype(const QUrl &url)
{
    Target target;
    if (const WorkerResult r = resolve(url, target, true); !r.success()) {
        return r;
    }
    if (target.noHost || target.isRoot() || target.isDrive()) {
        mimeType(QStringLiteral("inode/directory"));
        return WorkerResult::pass();
    }
    Attributes attr;
    bool exists = false;
    if (const WorkerResult r = attributes(target, attr, exists); !r.success()) {
        return r;
    }
    if (!exists) {
        return WorkerResult::fail(ERR_DOES_NOT_EXIST, url.toDisplayString());
    }
    mimeType(attr.isDir ? QStringLiteral("inode/directory") : QMimeDatabase().mimeTypeForFile(target.name, QMimeDatabase::MatchExtension).name());
    return WorkerResult::pass();
}

// ---------------------------------------------------------------- download

WorkerResult XbdmWorker::beginGet(const Target &target, const QUrl &url, quint32 &size)
{
    if (target.noHost || target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_IS_DIRECTORY, url.toDisplayString());
    }
    int code = 0;
    QString text;
    if (const WorkerResult r = command(QStringLiteral("GETFILE NAME=") + quoted(target.xpath), code, text); !r.success()) {
        return r;
    }
    if (code != Reply::Binary) {
        if (code < 400) {
            disconnectNow();
            return WorkerResult::fail(ERR_INTERNAL_SERVER, url.toDisplayString());
        }
        Attributes attr;
        bool exists = false;
        if (code != Reply::NotFound && attributes(target, attr, exists).success() && exists && attr.isDir) {
            return WorkerResult::fail(ERR_IS_DIRECTORY, url.toDisplayString());
        }
        return mapError(code, text, ERR_CANNOT_OPEN_FOR_READING, url.toDisplayString());
    }
    uchar raw[4];
    if (!readExact(reinterpret_cast<char *>(raw), 4)) {
        disconnectNow();
        return broken();
    }
    size = qFromLittleEndian<quint32>(raw);
    if (size == 0) { // a directory reads as an empty file: tell the two apart
        Attributes attr;
        bool exists = false;
        if (attributes(target, attr, exists).success() && exists && attr.isDir) {
            return WorkerResult::fail(ERR_IS_DIRECTORY, url.toDisplayString());
        }
    }
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::get(const QUrl &url)
{
    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    quint32 size = 0;
    if (const WorkerResult r = beginGet(target, url, size); !r.success()) {
        return r;
    }
    totalSize(size);

    QByteArray chunk;
    quint64 done = 0;
    bool typed = false;
    while (done < size) {
        chunk.resize(qMin<qint64>(ChunkSize, size - done));
        if (m_socket.bytesAvailable() == 0 && !m_socket.waitForReadyRead(ioTimeout())) {
            disconnectNow();
            return broken();
        }
        const qint64 n = m_socket.read(chunk.data(), chunk.size());
        if (n < 0) {
            disconnectNow();
            return broken();
        }
        if (n == 0) {
            continue;
        }
        chunk.resize(n);
        if (!typed) {
            mimeType(QMimeDatabase().mimeTypeForFileNameAndData(target.name, chunk).name());
            typed = true;
        }
        data(chunk);
        done += n;
        processedSize(done);
        if (wasKilled()) {
            disconnectNow(); // the rest of the file is still on the wire
            return WorkerResult::pass();
        }
    }
    if (!typed) {
        mimeType(QMimeDatabase().mimeTypeForFile(target.name, QMimeDatabase::MatchExtension).name());
    }
    data(QByteArray());
    return WorkerResult::pass();
}

// ---------------------------------------------------------------- upload

WorkerResult XbdmWorker::sendDevice(QIODevice &source, quint64 size, const Target &target, const QUrl &url, bool reportProgress)
{
    if (size > MaxUpload) {
        return WorkerResult::fail(ERR_WORKER_DEFINED, i18n("%1 is too large: the console accepts files of up to 4 GiB.", url.fileName()));
    }
    int code = 0;
    QString text;
    const QString cmd = QStringLiteral("SENDFILE NAME=%1 LENGTH=0x%2").arg(quoted(target.xpath), QString::number(size, 16));
    if (const WorkerResult r = command(cmd, code, text); !r.success()) {
        return r;
    }
    if (code != Reply::SendBinary) {
        if (code < 400) {
            disconnectNow();
            return WorkerResult::fail(ERR_INTERNAL_SERVER, url.toDisplayString());
        }
        return mapError(code, text, ERR_CANNOT_OPEN_FOR_WRITING, url.toDisplayString());
    }
    if (size == 0) {
        // The console has created the file and will not answer again on this
        // connection, so drop it; the next command reconnects.
        disconnectNow();
        return WorkerResult::pass();
    }

    QByteArray chunk;
    quint64 sent = 0;
    while (sent < size) {
        chunk.resize(qMin<qint64>(ChunkSize, size - sent));
        const qint64 n = source.read(chunk.data(), chunk.size());
        if (n <= 0) {
            removePartial(target);
            return WorkerResult::fail(ERR_CANNOT_READ, url.toDisplayString());
        }
        if (m_socket.write(chunk.constData(), n) != n || !flushWrites(4 * ChunkSize)) {
            removePartial(target);
            return broken();
        }
        sent += n;
        if (reportProgress) {
            processedSize(sent);
        }
        if (wasKilled()) {
            removePartial(target);
            return WorkerResult::fail(ERR_ABORTED, url.toDisplayString());
        }
    }
    if (!flushWrites() || !readStatus(code, text)) {
        disconnectNow();
        return broken();
    }
    if (code >= 400) {
        return mapError(code, text, ERR_CANNOT_WRITE, url.toDisplayString());
    }
    return WorkerResult::pass();
}

/*
    The console has to be told the length before the first byte, and KIO does
    not know it when it streams a put, so the data is spooled to a temporary
    file first. Copies from local files go through copy() instead, which knows
    the size and streams directly.

    No ".part" file is used: FATX names are limited to 42 characters, so adding
    a suffix would make valid names fail. A failed upload is removed instead.
*/
WorkerResult XbdmWorker::put(const QUrl &url, int permissions, JobFlags flags)
{
    Q_UNUSED(permissions)
    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    if (target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_WRITE_ACCESS_DENIED, url.toDisplayString());
    }
    if (flags & Resume) {
        return WorkerResult::fail(ERR_CANNOT_RESUME, url.toDisplayString());
    }
    bool existed = false;
    if (const WorkerResult r = requireAbsent(target, url, flags, existed); !r.success()) {
        return r;
    }

    QTemporaryFile spool;
    if (!spool.open()) {
        return WorkerResult::fail(ERR_CANNOT_WRITE, spool.fileTemplate());
    }
    QByteArray buffer;
    while (true) {
        dataReq();
        const int n = readData(buffer);
        if (n < 0) {
            return WorkerResult::fail(ERR_CANNOT_READ, url.toDisplayString());
        }
        if (n == 0) {
            break;
        }
        if (spool.write(buffer) != buffer.size()) {
            return WorkerResult::fail(ERR_DISK_FULL, spool.fileName());
        }
    }
    if (!spool.flush() || !spool.seek(0)) {
        return WorkerResult::fail(ERR_CANNOT_WRITE, spool.fileName());
    }

    if (const WorkerResult r = sendDevice(spool, quint64(spool.size()), target, url, false); !r.success()) {
        return r;
    }
    const QString modified = metaData(QStringLiteral("modified"));
    if (!modified.isEmpty()) {
        const QDateTime when = QDateTime::fromString(modified, Qt::ISODate);
        if (when.isValid()) {
            applyModificationTime(target, when.toSecsSinceEpoch());
        }
    }
    return WorkerResult::pass();
}

// ---------------------------------------------------------------- copy to and from local files

WorkerResult XbdmWorker::copy(const QUrl &src, const QUrl &dest, int permissions, JobFlags flags)
{
    Q_UNUSED(permissions)
    if (src.isLocalFile() && dest.scheme() == QLatin1String("xbdm")) {
        return copyFromLocal(src, dest, flags);
    }
    if (dest.isLocalFile() && src.scheme() == QLatin1String("xbdm")) {
        return copyToLocal(src, dest, flags);
    }
    return WorkerResult::fail(ERR_UNSUPPORTED_ACTION, src.toDisplayString()); // KIO falls back to get + put
}

WorkerResult XbdmWorker::copyFromLocal(const QUrl &src, const QUrl &dest, JobFlags flags)
{
    const QString localPath = src.toLocalFile();
    const QFileInfo info(localPath);
    if (!info.exists()) {
        return WorkerResult::fail(ERR_DOES_NOT_EXIST, localPath);
    }
    if (info.isDir()) {
        return WorkerResult::fail(ERR_IS_DIRECTORY, localPath);
    }
    QFile file(localPath);
    if (!file.open(QIODevice::ReadOnly)) {
        return WorkerResult::fail(ERR_CANNOT_OPEN_FOR_READING, localPath);
    }

    Target target;
    if (const WorkerResult r = resolve(dest, target); !r.success()) {
        return r;
    }
    if (target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_WRITE_ACCESS_DENIED, dest.toDisplayString());
    }
    bool existed = false;
    if (const WorkerResult r = requireAbsent(target, dest, flags, existed); !r.success()) {
        return r;
    }

    const quint64 size = quint64(file.size());
    totalSize(size);
    if (const WorkerResult r = sendDevice(file, size, target, dest, true); !r.success()) {
        return r;
    }
    applyModificationTime(target, info.lastModified().toSecsSinceEpoch());
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::copyToLocal(const QUrl &src, const QUrl &dest, JobFlags flags)
{
    const QString localPath = dest.toLocalFile();
    const QFileInfo info(localPath);
    if (info.exists()) {
        if (info.isDir()) {
            return WorkerResult::fail(ERR_DIR_ALREADY_EXIST, localPath);
        }
        if (!(flags & Overwrite)) {
            return WorkerResult::fail(ERR_FILE_ALREADY_EXIST, localPath);
        }
    }

    Target target;
    if (const WorkerResult r = resolve(src, target); !r.success()) {
        return r;
    }
    Attributes attr;
    bool exists = false;
    if (const WorkerResult r = attributes(target, attr, exists); !r.success()) {
        return r;
    }
    quint32 size = 0;
    if (const WorkerResult r = beginGet(target, src, size); !r.success()) {
        return r;
    }
    totalSize(size);

    // QSaveFile: the destination only appears, or is only replaced, once complete.
    QSaveFile file(localPath);
    if (!file.open(QIODevice::WriteOnly)) {
        disconnectNow();
        return WorkerResult::fail(ERR_CANNOT_OPEN_FOR_WRITING, localPath);
    }
    QByteArray chunk;
    quint64 done = 0;
    while (done < size) {
        chunk.resize(qMin<qint64>(ChunkSize, size - done));
        if (m_socket.bytesAvailable() == 0 && !m_socket.waitForReadyRead(ioTimeout())) {
            disconnectNow();
            return broken();
        }
        const qint64 n = m_socket.read(chunk.data(), chunk.size());
        if (n < 0) {
            disconnectNow();
            return broken();
        }
        if (file.write(chunk.constData(), n) != n) {
            disconnectNow();
            return WorkerResult::fail(ERR_DISK_FULL, localPath);
        }
        done += n;
        processedSize(done);
        if (wasKilled()) {
            disconnectNow();
            return WorkerResult::fail(ERR_ABORTED, localPath);
        }
    }
    if (!file.commit()) {
        return WorkerResult::fail(ERR_CANNOT_WRITE, localPath);
    }
    if (exists && attr.modified > 0) {
        struct timespec times[2];
        times[0].tv_sec = times[1].tv_sec = time_t(attr.modified);
        times[0].tv_nsec = times[1].tv_nsec = 0;
        ::utimensat(AT_FDCWD, QFile::encodeName(localPath).constData(), times, 0); // best effort
    }
    return WorkerResult::pass();
}

// ---------------------------------------------------------------- namespace

WorkerResult XbdmWorker::rename(const QUrl &src, const QUrl &dest, JobFlags flags)
{
    if (src.host() != dest.host() || src.port(DefaultPort) != dest.port(DefaultPort)) {
        return WorkerResult::fail(ERR_UNSUPPORTED_ACTION, src.toDisplayString()); // KIO copies and deletes instead
    }
    Target from;
    Target to;
    if (const WorkerResult r = resolve(src, from); !r.success()) {
        return r;
    }
    if (const WorkerResult r = resolve(dest, to); !r.success()) {
        return r;
    }
    if (from.isRoot() || from.isDrive() || to.isRoot() || to.isDrive()) {
        return WorkerResult::fail(ERR_CANNOT_RENAME, src.toDisplayString());
    }

    Attributes existing;
    bool exists = false;
    if (const WorkerResult r = attributes(to, existing, exists); !r.success()) {
        return r;
    }
    // Names differing only in case are the same entry on FATX: that is a plain rename.
    if (exists && from.xpath.compare(to.xpath, Qt::CaseInsensitive) != 0) {
        if (existing.isDir) {
            return WorkerResult::fail(ERR_DIR_ALREADY_EXIST, dest.toDisplayString());
        }
        if (!(flags & Overwrite)) {
            return WorkerResult::fail(ERR_FILE_ALREADY_EXIST, dest.toDisplayString());
        }
        if (const WorkerResult r = simple(QStringLiteral("DELETE NAME=") + quoted(to.xpath), ERR_CANNOT_DELETE, dest.toDisplayString()); !r.success()) {
            return r;
        }
    }
    return simple(QStringLiteral("RENAME NAME=%1 NEWNAME=%2").arg(quoted(from.xpath), quoted(to.xpath)), ERR_CANNOT_RENAME, src.toDisplayString());
}

WorkerResult XbdmWorker::del(const QUrl &url, bool isFile)
{
    // Deleting a console from the list forgets one that was added by hand.
    // Nothing is sent to the console, so this also works while it is off.
    if (!url.host().isEmpty() && url.path().remove(QLatin1Char('/')).isEmpty()) {
        QList<SavedConsole> saved = savedConsoles();
        const qsizetype before = saved.size();
        saved.removeIf([&url](const SavedConsole &c) {
            return c.host().compare(url.host(), Qt::CaseInsensitive) == 0 || c.name.compare(url.host(), Qt::CaseInsensitive) == 0;
        });
        if (saved.size() == before) {
            return WorkerResult::fail(ERR_WORKER_DEFINED, i18n("%1 was found on the network and cannot be removed from the list.", url.host()));
        }
        return writeSavedConsoles(saved) ? WorkerResult::pass() : WorkerResult::fail(ERR_CANNOT_DELETE, url.toDisplayString());
    }

    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    if (target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_ACCESS_DENIED, url.toDisplayString());
    }
    const QString cmd = QStringLiteral("DELETE NAME=") + quoted(target.xpath) + (isFile ? QString() : QStringLiteral(" DIR"));
    const WorkerResult result = simple(cmd, isFile ? ERR_CANNOT_DELETE : ERR_CANNOT_RMDIR, url.toDisplayString());
    if (!isFile && result.error() == ERR_ACCESS_DENIED) { // the console's answer for a non-empty directory
        return WorkerResult::fail(ERR_CANNOT_RMDIR, url.toDisplayString());
    }
    return result;
}

WorkerResult XbdmWorker::mkdir(const QUrl &url, int permissions)
{
    Q_UNUSED(permissions)
    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    if (target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_ACCESS_DENIED, url.toDisplayString());
    }
    Attributes attr;
    bool exists = false;
    if (const WorkerResult r = attributes(target, attr, exists); !r.success()) {
        return r;
    }
    if (exists) {
        return WorkerResult::fail(attr.isDir ? ERR_DIR_ALREADY_EXIST : ERR_FILE_ALREADY_EXIST, url.toDisplayString());
    }
    return simple(QStringLiteral("MKDIR NAME=") + quoted(target.xpath), ERR_CANNOT_MKDIR, url.toDisplayString());
}

// FATX has no permissions. Succeeding quietly keeps copies from reporting an error per file.
WorkerResult XbdmWorker::chmod(const QUrl &url, int permissions)
{
    Q_UNUSED(url)
    Q_UNUSED(permissions)
    return WorkerResult::pass();
}

WorkerResult XbdmWorker::setModificationTime(const QUrl &url, const QDateTime &mtime)
{
    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    if (target.isRoot() || target.isDrive()) {
        return WorkerResult::fail(ERR_CANNOT_SETTIME, url.toDisplayString());
    }
    Attributes attr;
    bool exists = false;
    if (const WorkerResult r = attributes(target, attr, exists); !r.success()) {
        return r;
    }
    if (!exists) {
        return WorkerResult::fail(ERR_DOES_NOT_EXIST, url.toDisplayString());
    }
    const quint64 changed = unixToFiletime(mtime.toSecsSinceEpoch());
    const quint64 created = attr.created > 0 ? unixToFiletime(attr.created) : changed;
    const QString cmd = QStringLiteral("SETFILEATTRIBUTES NAME=%1 CREATEHI=0x%2 CREATELO=0x%3 CHANGEHI=0x%4 CHANGELO=0x%5")
                            .arg(quoted(target.xpath))
                            .arg(quint32(created >> 32), 8, 16, QLatin1Char('0'))
                            .arg(quint32(created & 0xFFFFFFFFULL), 8, 16, QLatin1Char('0'))
                            .arg(quint32(changed >> 32), 8, 16, QLatin1Char('0'))
                            .arg(quint32(changed & 0xFFFFFFFFULL), 8, 16, QLatin1Char('0'));
    return simple(cmd, ERR_CANNOT_SETTIME, url.toDisplayString());
}

WorkerResult XbdmWorker::fileSystemFreeSpace(const QUrl &url)
{
    Target target;
    if (const WorkerResult r = resolve(url, target); !r.success()) {
        return r;
    }
    if (target.isRoot()) {
        return WorkerResult::fail(ERR_UNSUPPORTED_ACTION, url.toDisplayString());
    }
    QStringList lines;
    int code = 0;
    const QString cmd = QStringLiteral("DRIVEFREESPACE NAME=") + quoted(target.drive + QLatin1String(":\\"));
    if (const WorkerResult r = multiline(cmd, lines, code); !r.success()) {
        return r;
    }
    if (code != Reply::Multiline) {
        return mapError(code, QString(), ERR_CANNOT_STAT, url.toDisplayString());
    }
    Fields all;
    for (const QString &line : std::as_const(lines)) {
        all.insert(parseFields(line));
    }
    setMetaData(QStringLiteral("total"), QString::number(number64(all, "totalbyteshi", "totalbyteslo")));
    setMetaData(QStringLiteral("available"), QString::number(number64(all, "freetocallerhi", "freetocallerlo")));
    return WorkerResult::pass();
}

// ---------------------------------------------------------------- plugin

class KIOPluginForMetaData : public QObject
{
    Q_OBJECT
    Q_PLUGIN_METADATA(IID "org.kde.kio.worker.xbdm" FILE "xbdm.json")
};

extern "C" int Q_DECL_EXPORT kdemain(int argc, char **argv)
{
    QCoreApplication app(argc, argv);
    app.setApplicationName(QStringLiteral("kio_xbdm"));
    KLocalizedString::setApplicationDomain(QByteArrayLiteral("kio6_xbdm"));
    if (argc != 4) {
        fprintf(stderr, "Usage: kio_xbdm protocol domain-socket1 domain-socket2\n");
        return -1;
    }
    XbdmWorker worker(argv[2], argv[3]);
    worker.dispatchLoop();
    return 0;
}

#include "xbdmworker.moc"
