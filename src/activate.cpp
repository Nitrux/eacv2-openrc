// SPDX-License-Identifier: BSD-3-Clause
// Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <climits>
#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fcntl.h>
#include <iostream>
#include <poll.h>
#include <signal.h>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#include <utility>

namespace {
using Clock = std::chrono::steady_clock;
using Seconds = std::chrono::duration<double>;

[[noreturn]] void fail(const char* operation)
{
    throw std::runtime_error(std::string(operation) + ": " + std::strerror(errno));
}

class Fd {
public:
    explicit Fd(int value = -1) : value_(value) { if (value < 0) fail("open descriptor"); }
    ~Fd() { if (value_ >= 0) close(value_); }
    Fd(const Fd&) = delete;
    Fd& operator=(const Fd&) = delete;
    Fd(Fd&& other) noexcept : value_(std::exchange(other.value_, -1)) {}
    int get() const { return value_; }
private:
    int value_;
};

struct Options {
    std::string executable = "/usr/local/bin/easyanticheat_eos";
    std::string socketName = "easyanticheat_eos";
    double startupTimeout = 10;
    double stopTimeout = 10;
    double startInterval = 10;
    int startBurst = 20;
    int readyFd = -1;
};

double positiveNumber(const std::string& value)
{
    std::size_t end = 0;
    double number = std::stod(value, &end);
    if (end != value.size() || !(number > 0 && number <= 3600))
        throw std::runtime_error("timeouts must be positive and at most 3600 seconds");
    return number;
}

Options arguments(int argc, char** argv)
{
    Options options;
    for (int i = 1; i < argc; ++i) {
        const std::string key = argv[i];
        if (key == "--help") {
            std::cout << "Usage: eacv2-openrc-activate [--executable PATH] [--socket-name NAME]\n"
                         "  [--startup-timeout SECONDS] [--stop-timeout SECONDS]\n"
                         "  [--start-limit-interval SECONDS] [--start-limit-burst COUNT] [--ready-fd FD]\n";
            std::exit(0);
        }
        if (++i == argc) throw std::runtime_error("missing value for " + key);
        const std::string value = argv[i];
        if (key == "--executable") options.executable = value;
        else if (key == "--socket-name") options.socketName = value;
        else if (key == "--startup-timeout") options.startupTimeout = positiveNumber(value);
        else if (key == "--stop-timeout") options.stopTimeout = positiveNumber(value);
        else if (key == "--start-limit-interval") options.startInterval = positiveNumber(value);
        else if (key == "--start-limit-burst" || key == "--ready-fd") {
            std::size_t end = 0;
            const long number = std::stol(value, &end);
            if (end != value.size() || number < (key == "--ready-fd" ? 3 : 1) || number > INT_MAX)
                throw std::runtime_error("invalid value for " + key);
            if (key == "--ready-fd") options.readyFd = static_cast<int>(number);
            else options.startBurst = static_cast<int>(number);
        } else throw std::runtime_error("unknown option: " + key);
    }
    sockaddr_un address{};
    if (options.socketName.empty() || options.socketName.size() >= sizeof(address.sun_path))
        throw std::runtime_error("invalid abstract socket name");
    if (options.executable.empty() || options.executable.front() != '/')
        throw std::runtime_error("the executable path must be absolute");
    return options;
}

Fd listener(const std::string& name)
{
    Fd fd(socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0));
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path + 1, name.data(), name.size());
    const auto length = static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) + 1 + name.size());
    if (bind(fd.get(), reinterpret_cast<sockaddr*>(&address), length) < 0) fail("bind activation socket");
    if (listen(fd.get(), SOMAXCONN) < 0) fail("listen");
    return fd;
}

Fd notificationSocket(std::string& name)
{
    Fd fd(socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0));
    const int enabled = 1;
    if (setsockopt(fd.get(), SOL_SOCKET, SO_PASSCRED, &enabled, sizeof(enabled)) < 0) fail("SO_PASSCRED");
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    // Linux assigns an unused abstract name when only the family is supplied.
    if (bind(fd.get(), reinterpret_cast<sockaddr*>(&address), offsetof(sockaddr_un, sun_path)) < 0)
        fail("bind notification socket");
    socklen_t length = sizeof(address);
    if (getsockname(fd.get(), reinterpret_cast<sockaddr*>(&address), &length) < 0) fail("getsockname");
    name = "@" + std::string(address.sun_path + 1, length - offsetof(sockaddr_un, sun_path) - 1);
    return fd;
}

bool notification(int fd, pid_t mainPid)
{
    bool ready = false;
    // Bound work per iteration so an unrelated sender cannot starve timeouts.
    for (int count = 0; count < 32; ++count) {
        std::array<char, 4096> data{};
        alignas(cmsghdr) std::array<char, CMSG_SPACE(sizeof(ucred)) + CMSG_SPACE(16 * sizeof(int))> control{};
        iovec vector{data.data(), data.size()};
        msghdr message{};
        message.msg_iov = &vector;
        message.msg_iovlen = 1;
        message.msg_control = control.data();
        message.msg_controllen = control.size();
        const ssize_t size = recvmsg(fd, &message, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
        if (size < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            if (errno == EINTR) continue;
            fail("receive readiness notification");
        }
        pid_t sender = -1;
        for (cmsghdr* header = CMSG_FIRSTHDR(&message); header; header = CMSG_NXTHDR(&message, header)) {
            if (header->cmsg_level != SOL_SOCKET) continue;
            if (header->cmsg_type == SCM_CREDENTIALS && header->cmsg_len >= CMSG_LEN(sizeof(ucred))) {
                ucred credentials{};
                std::memcpy(&credentials, CMSG_DATA(header), sizeof(credentials));
                sender = credentials.pid;
            } else if (header->cmsg_type == SCM_RIGHTS && header->cmsg_len >= CMSG_LEN(0)) {
                const auto bytes = header->cmsg_len - CMSG_LEN(0);
                for (std::size_t offset = 0; offset + sizeof(int) <= bytes; offset += sizeof(int)) {
                    int received;
                    std::memcpy(&received, CMSG_DATA(header) + offset, sizeof(received));
                    close(received);
                }
            }
        }
        if (mainPid <= 0 || sender != mainPid || (message.msg_flags & (MSG_TRUNC | MSG_CTRUNC))) continue;
        const std::string payload(data.data(), static_cast<std::size_t>(size));
        if (payload.find('\0') != std::string::npos) continue;
        std::istringstream fields(payload);
        std::string field;
        while (std::getline(fields, field))
            if (field == "READY=1") ready = true;
    }
    return ready;
}

void closeExtraDescriptors(long limit)
{
#ifdef SYS_close_range
    if (syscall(SYS_close_range, 4u, ~0u, 0u) == 0) return;
#endif
    for (long fd = 4; fd < limit; ++fd) close(static_cast<int>(fd));
}

class Activation {
public:
    explicit Activation(Options options) : options_(std::move(options)) {}
    ~Activation()
    {
        if (child_ > 0) {
            kill(-child_, SIGKILL);
            while (waitpid(child_, nullptr, 0) < 0 && errno == EINTR) {}
        }
    }

    int run()
    {
        if (access(options_.executable.c_str(), X_OK) < 0) fail("access EAC executable");
        const Fd listening = listener(options_.socketName);
        std::string notifyName;
        const Fd notify = notificationSocket(notifyName);
        struct sigaction action{};
        action.sa_handler = SIG_DFL;
        sigemptyset(&action.sa_mask);
        for (int number : {SIGCHLD, SIGTERM, SIGINT, SIGHUP}) {
            if (sigaction(number, &action, nullptr) < 0) fail("restore activation signal disposition");
        }
        sigset_t mask;
        sigemptyset(&mask);
        for (int signal : {SIGCHLD, SIGTERM, SIGINT, SIGHUP}) sigaddset(&mask, signal);
        if (sigprocmask(SIG_BLOCK, &mask, nullptr) < 0) fail("block signals");
        const Fd signals(signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC));
        signal(SIGPIPE, SIG_IGN);
        if (options_.readyFd >= 0) {
            if (write(options_.readyFd, "\n", 1) != 1) fail("notify OpenRC");
            close(options_.readyFd);
        }
        std::cerr << "Listening on @" << options_.socketName << '\n';
        bool stopping = false;
        bool ready = false;
        bool killing = false;
        bool throttled = false;
        Clock::time_point deadline;
        std::deque<Clock::time_point> starts;
        while (true) {
            if (child_ > 0) {
                siginfo_t status{};
                if (waitid(P_PID, static_cast<id_t>(child_), &status, WEXITED | WNOHANG | WNOWAIT) < 0)
                    fail("inspect EAC process");
                if (status.si_pid == child_) {
                    // Hold the main PID until its group has been stopped, avoiding PID reuse.
                    kill(-child_, SIGKILL);
                    while (waitpid(child_, nullptr, 0) < 0 && errno == EINTR) {}
                    std::cerr << "EAC exited: status=" << status.si_status << " ready=" << ready << '\n';
                    child_ = 0;
                    ready = false;
                    killing = false;
                }
            }
            if (stopping && child_ == 0) return 0;
            auto now = Clock::now();
            while (!starts.empty() && now - starts.front() >= Seconds(options_.startInterval)) starts.pop_front();
            const bool limited = starts.size() >= static_cast<std::size_t>(options_.startBurst);
            if (limited && !throttled) std::cerr << "Activation start limit reached; waiting for the interval to expire\n";
            throttled = limited;
            int timeout = -1;
            if (limited && !child_ && !stopping)
                timeout = milliseconds(Seconds(options_.startInterval) - (now - starts.front()));
            if (child_ > 0 && (stopping || !ready)) {
                if (now >= deadline) {
                    if (!killing) {
                        std::cerr << (stopping ? "EAC stop timeout\n" : "EAC readiness timeout\n");
                        kill(-child_, SIGKILL);
                        killing = true;
                    }
                    timeout = 10;
                } else timeout = milliseconds(deadline - now);
            }
            std::array<pollfd, 3> descriptors{{
                {signals.get(), POLLIN, 0},
                {notify.get(), POLLIN, 0},
                {listening.get(), static_cast<short>(!stopping && !child_ && !limited ? POLLIN : 0), 0},
            }};
            const int result = poll(descriptors.data(), descriptors.size(), timeout);
            if (result < 0) {
                if (errno == EINTR) continue;
                fail("poll activation sockets");
            }
            if (descriptors[0].revents & POLLIN) {
                signalfd_siginfo info{};
                while (read(signals.get(), &info, sizeof(info)) == sizeof(info)) {
                    if (info.ssi_signo != SIGCHLD && !stopping) {
                        stopping = true;
                        deadline = Clock::now() + std::chrono::duration_cast<Clock::duration>(Seconds(options_.stopTimeout));
                        if (child_ > 0) kill(-child_, SIGTERM);
                    }
                }
            }
            if (descriptors[1].revents & POLLIN) {
                if (notification(notify.get(), child_) && !stopping && !ready && !killing) {
                    ready = true;
                    std::cerr << "EAC main process is ready\n";
                }
            }
            if (!stopping && !child_ && (descriptors[2].revents & POLLIN)) {
                starts.push_back(Clock::now());
                spawn(listening.get(), notifyName);
                deadline = Clock::now() + std::chrono::duration_cast<Clock::duration>(Seconds(options_.startupTimeout));
                ready = false;
                killing = false;
            }
        }
    }

private:
    template<class Duration> static int milliseconds(Duration duration)
    {
        return static_cast<int>(std::clamp<long long>(
            std::chrono::duration_cast<std::chrono::milliseconds>(duration).count(), 1, INT_MAX));
    }

    void spawn(int socket, const std::string& notifyName)
    {
        const pid_t parent = getpid();
        const long fdLimit = sysconf(_SC_OPEN_MAX);
        const pid_t pid = fork();
        if (pid < 0) fail("fork EAC process");
        if (pid == 0) {
            auto die = [](const char* operation) { std::perror(operation); _exit(127); };
            if (setpgid(0, 0) < 0) die("create EAC process group");
            if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0) die("set EAC parent death signal");
            if (getppid() != parent) _exit(127);
            if (socket != 3 && dup2(socket, 3) < 0) die("pass activation socket");
            if (fcntl(3, F_SETFD, 0) < 0) die("inherit activation socket");
            closeExtraDescriptors(fdLimit > 0 ? fdLimit : 1024);
            sigset_t empty;
            sigemptyset(&empty);
            if (sigprocmask(SIG_SETMASK, &empty, nullptr) < 0) die("restore EAC signal mask");
            signal(SIGPIPE, SIG_DFL);
            const std::string pidString = std::to_string(getpid());
            for (const auto& variable : {
                    std::pair{"EAC_MODE_SERVICE", "1"}, std::pair{"LISTEN_FDS", "1"},
                    std::pair{"LISTEN_PID", pidString.c_str()},
                    std::pair{"LISTEN_FDNAMES", "easyanticheat_eos.socket"},
                    std::pair{"NOTIFY_SOCKET", notifyName.c_str()}}) {
                if (setenv(variable.first, variable.second, 1) < 0) die("set activation environment");
            }
            execl(options_.executable.c_str(), options_.executable.c_str(), static_cast<char*>(nullptr));
            die("execute EAC");
        }
        child_ = pid;
        // Either side may reach this first; the child also establishes its group.
        if (setpgid(pid, pid) < 0 && errno != EACCES && errno != ESRCH) fail("set EAC process group");
        std::cerr << "Activated EAC main process " << pid << '\n';
    }

    Options options_;
    pid_t child_ = 0;
};
} // namespace

int main(int argc, char** argv)
{
    try {
        return Activation(arguments(argc, argv)).run();
    } catch (const std::exception& error) {
        std::cerr << "eacv2-openrc-activate: " << error.what() << '\n';
        return 1;
    }
}
