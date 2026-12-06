// One private connection to the owning watcher. Game work stays on the main queue.
#import <Foundation/Foundation.h>
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <objc/runtime.h>
#include <poll.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

NSDictionary *bongo_runtime_execute(NSString *app, NSDictionary *request, BOOL (^canRun)(void));

static const uint32_t maxFrame = 2 * 1024 * 1024;
static const char *connectionKeyName = "bongoRuntimeActiveConnection";

static BOOL transfer(int fd, void *data, size_t size, BOOL writing) {
    char *cursor = data;
    while (size) {
        ssize_t count = writing ? send(fd, cursor, size, 0) : recv(fd, cursor, size, 0);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            return NO;
        cursor += count;
        size -= (size_t)count;
    }
    return YES;
}

static NSDictionary *readFrame(int fd) {
    uint32_t size;
    if (!transfer(fd, &size, sizeof(size), NO))
        return nil;
    size = ntohl(size);
    if (size == 0 || size > maxFrame)
        return nil;
    NSMutableData *data = [NSMutableData dataWithLength:size];
    if (!transfer(fd, data.mutableBytes, size, NO))
        return nil;
    id message = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [message isKindOfClass:NSDictionary.class] ? message : nil;
}

static BOOL writeFrame(int fd, NSDictionary *message) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:message options:0 error:nil];
    if (data.length == 0 || data.length > maxFrame)
        return NO;
    uint32_t size = htonl((uint32_t)data.length);
    return transfer(fd, &size, sizeof(size), YES) &&
           transfer(fd, (void *)data.bytes, data.length, YES);
}

@interface BongoRuntimeConnection : NSObject
@property(atomic) BOOL active;
@property(nonatomic) BOOL busy;
@property(nonatomic) int fd;
@property(nonatomic) unsigned long long lastID;
@property(nonatomic, copy) NSString *app;
@property(nonatomic, strong) dispatch_queue_t io;
@property(nonatomic, strong) dispatch_source_t source;
- (BOOL)start;
@end

@implementation BongoRuntimeConnection
- (BOOL)canRun {
    @synchronized (self) {
        if (!self.active)
            return NO;
        // Any unread frame or hangup invalidates queued work. Only one request is allowed.
        struct pollfd socket = {.fd = self.fd, .events = POLLIN};
        return poll(&socket, 1, 0) == 0;
    }
}

- (void)finish {
    @synchronized (self) {
        self.active = NO;
    }
    if (self.source) {
        dispatch_source_cancel(self.source);
        self.source = nil;
    }
}

- (void)readable {
    if (!self.active)
        return;
    NSDictionary *incoming = readFrame(self.fd);
    NSNumber *sequence = incoming[@"id"];
    if (![sequence isKindOfClass:NSNumber.class] || sequence.unsignedLongLongValue <= self.lastID) {
        [self finish];
        return;
    }
    self.lastID = sequence.unsignedLongLongValue;
    if ([incoming[@"action"] isEqual:@"close"]) {
        self.active = NO;
        writeFrame(self.fd, @{@"event" : @"closed", @"id" : sequence});
        [self finish];
        return;
    }
    NSNumber *requestedDeadline = incoming[@"expiresUnixTime"];
    if (self.busy || ![requestedDeadline isKindOfClass:NSNumber.class]) {
        [self finish];
        return;
    }
    NSTimeInterval deadline = MIN(requestedDeadline.doubleValue,
                                  NSDate.date.timeIntervalSince1970 + 8);
    NSMutableDictionary *request = [incoming mutableCopy];
    request[@"expiresUnixTime"] = @(deadline);
    self.busy = YES;
    dispatch_async(dispatch_get_main_queue(), ^{
      @autoreleasepool {
          NSDictionary *result = bongo_runtime_execute(self.app, request, ^BOOL {
            return NSDate.date.timeIntervalSince1970 <= deadline && [self canRun];
          });
          dispatch_async(self.io, ^{
            @autoreleasepool {
                self.busy = NO;
                if (self.active && !writeFrame(self.fd, @{
                    @"event" : @"reply", @"id" : sequence, @"data" : result
                }))
                    [self finish];
            }
          });
      }
    });
}

- (BOOL)start {
    self.io = dispatch_queue_create("BongoRuntimeIPC", DISPATCH_QUEUE_SERIAL);
    const int fd = self.fd;
    self.source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)fd, 0, self.io);
    if (!self.source) {
        close(fd);
        return NO;
    }
    self.active = YES;
    dispatch_source_set_cancel_handler(self.source, ^{
      Class owner = NSProcessInfo.class;
      @synchronized (owner) {
          objc_setAssociatedObject(owner, sel_registerName(connectionKeyName), nil,
                                   OBJC_ASSOCIATION_RETAIN_NONATOMIC);
          close(fd);
      }
    });
    dispatch_source_set_event_handler(self.source, ^{
      @autoreleasepool {
          [self readable];
      }
    });
    dispatch_activate(self.source);
    dispatch_async(self.io, ^{
      @autoreleasepool {
          if (self.active &&
              !writeFrame(fd, @{@"event" : @"hello", @"version" : @1, @"pid" : @(getpid())}))
              [self finish];
      }
    });
    return YES;
}
@end

__attribute__((visibility("default"))) int bongo_runtime_connect(const char *app, const char *path,
                                                                 int owner) {
    @autoreleasepool {
        NSString *application = app ? [NSString stringWithUTF8String:app] : nil;
        struct sockaddr_un address = {.sun_family = AF_UNIX};
        if (!application || !path || strlen(path) >= sizeof(address.sun_path) || owner <= 1)
            return 0;
        // All builds share one connection lease without sharing their Objective-C classes.
        Class anchor = NSProcessInfo.class;
        SEL key = sel_registerName(connectionKeyName);
        @synchronized (anchor) {
            if (objc_getAssociatedObject(anchor, key))
                return 2;
            strlcpy(address.sun_path, path, sizeof(address.sun_path));
            int fd = socket(AF_UNIX, SOCK_STREAM, 0);
            if (fd < 0)
                return 0;
            int noSignal = 1;
            struct timeval timeout = {.tv_sec = 1};
            pid_t peer = 0;
            socklen_t length = sizeof(peer);
            if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 ||
                setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, sizeof(noSignal)) < 0 ||
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) < 0 ||
                setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0 ||
                connect(fd, (struct sockaddr *)&address, sizeof(address)) < 0 ||
                getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &peer, &length) < 0 || peer != owner) {
                close(fd);
                return 0;
            }
            BongoRuntimeConnection *connection = [BongoRuntimeConnection new];
            connection.fd = fd;
            connection.app = application;
            if (![connection start])
                return 0;
            objc_setAssociatedObject(anchor, key, @YES, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        }
        return 1;
    }
}
