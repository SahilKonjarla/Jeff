// Optional Mac transport for one Desktop Proof text-to-audio session.
// It owns TLS/WebSocket framing only; Python owns authorization and event validation.
#import <Foundation/Foundation.h>
#include <stdint.h>
#include <string.h>

#define EXPORT __attribute__((visibility("default")))
static const NSUInteger JeffMessageLimit = 65536;

@interface JeffNoRedirects : NSObject <NSURLSessionTaskDelegate>
@end
@implementation JeffNoRedirects
- (void)URLSession:(__unused NSURLSession *)session
              task:(__unused NSURLSessionTask *)task
 willPerformHTTPRedirection:(__unused NSHTTPURLResponse *)response
        newRequest:(__unused NSURLRequest *)request
 completionHandler:(void (^)(NSURLRequest *))complete {
    complete(nil);
}
@end

@interface JeffSocket : NSObject
@property(nonatomic, strong) NSURLSession *session;
@property(nonatomic, strong) NSURLSessionWebSocketTask *task;
@property(nonatomic, strong) NSCondition *condition;
@property(nonatomic, strong) NSData *message;
@property(nonatomic) BOOL receiving;
@property(nonatomic) BOOL failed;
@end
@implementation JeffSocket
@end

EXPORT void *JeffRealtimeOpen(const char *credential) {
    @autoreleasepool {
        if (!credential || !*credential) return NULL;
        NSString *key = [NSString stringWithUTF8String:credential];
        if (!key || key.length > 4096) return NULL;
        NSURL *endpoint = [NSURL URLWithString:
            @"wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"];
        NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:endpoint];
        [request setValue:[@"Bearer " stringByAppendingString:key]
       forHTTPHeaderField:@"Authorization"];
        NSURLSessionConfiguration *config = NSURLSessionConfiguration.ephemeralSessionConfiguration;
        config.timeoutIntervalForRequest = 15.0;
        config.timeoutIntervalForResource = 20.0;
        config.URLCache = nil;
        config.HTTPCookieStorage = nil;
        config.URLCredentialStorage = nil;
        config.connectionProxyDictionary = @{};
        JeffSocket *link = [JeffSocket new];
        link.condition = [NSCondition new];
        link.session = [NSURLSession sessionWithConfiguration:config
            delegate:[JeffNoRedirects new] delegateQueue:nil];
        link.task = [link.session webSocketTaskWithRequest:request];
        link.task.maximumMessageSize = JeffMessageLimit;
        [link.task resume];
        return (__bridge_retained void *)link;
    }
}

EXPORT int JeffRealtimeSend(void *handle, const void *bytes, size_t length) {
    @autoreleasepool {
        if (!handle || !bytes || !length || length > JeffMessageLimit) return -1;
        JeffSocket *link = (__bridge JeffSocket *)handle;
        NSString *payload = [[NSString alloc] initWithBytes:bytes length:length
                                                  encoding:NSUTF8StringEncoding];
        if (!payload) return -1;
        dispatch_semaphore_t complete = dispatch_semaphore_create(0);
        __block BOOL ok = NO;
        [link.task sendMessage:[[NSURLSessionWebSocketMessage alloc] initWithString:payload]
             completionHandler:^(NSError *error) {
                ok = (error == nil);
                dispatch_semaphore_signal(complete);
             }];
        if (dispatch_semaphore_wait(complete, dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC))) {
            return -1;
        }
        return ok ? 0 : -1;
    }
}

// Positive length is an event; zero means no event yet; negative means refuse the stream.
EXPORT int JeffRealtimeReceive(void *handle, void *output, size_t capacity) {
    @autoreleasepool {
        if (!handle || !output || !capacity || capacity > JeffMessageLimit) return -1;
        JeffSocket *link = (__bridge JeffSocket *)handle;
        [link.condition lock];
        if (!link.receiving && !link.message && !link.failed) {
            link.receiving = YES;
            [link.condition unlock];
            [link.task receiveMessageWithCompletionHandler:
                ^(NSURLSessionWebSocketMessage *frame, NSError *error) {
                    NSData *text = frame.type == NSURLSessionWebSocketMessageTypeString
                        ? [frame.string dataUsingEncoding:NSUTF8StringEncoding] : nil;
                    [link.condition lock];
                    link.receiving = NO;
                    link.failed = error != nil || !text.length || text.length > JeffMessageLimit;
                    if (!link.failed) link.message = text;
                    [link.condition signal];
                    [link.condition unlock];
                }];
            [link.condition lock];
        }
        NSDate *until = [NSDate dateWithTimeIntervalSinceNow:0.2];
        while (!link.failed && !link.message && [link.condition waitUntilDate:until]) {}
        int result = 0;
        if (link.failed || link.message.length > capacity) {
            result = -1;
        } else if (link.message) {
            [link.message getBytes:output length:link.message.length];
            result = (int)link.message.length;
            link.message = nil;
        }
        [link.condition unlock];
        return result;
    }
}

EXPORT void JeffRealtimeClose(void *handle) {
    @autoreleasepool {
        if (!handle) return;
        JeffSocket *link = (__bridge_transfer JeffSocket *)handle;
        [link.task cancelWithCloseCode:NSURLSessionWebSocketCloseCodeGoingAway reason:nil];
        [link.session invalidateAndCancel];
    }
}
