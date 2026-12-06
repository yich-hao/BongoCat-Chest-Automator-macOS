// Synchronous game actions on the existing Unity main thread.
#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <stdint.h>

#define MONO_APIS(X)                                                                               \
    X(void *, mono_get_root_domain, (void))                                                        \
    X(void *, mono_thread_attach, (void *))                                                        \
    X(void *, mono_thread_current, (void))                                                         \
    X(void, mono_thread_detach, (void *))                                                          \
    X(void *, mono_domain_assembly_open, (void *, const char *))                                   \
    X(void *, mono_assembly_get_image, (void *))                                                   \
    X(void *, mono_class_from_name, (void *, const char *, const char *))                          \
    X(void *, mono_class_get_parent, (void *))                                                     \
    X(void *, mono_object_get_class, (void *))                                                     \
    X(int, mono_class_is_valuetype, (void *))                                                      \
    X(void *, mono_class_get_method_from_name, (void *, const char *, int))                        \
    X(void *, mono_runtime_invoke, (void *, void *, void **, void **))                             \
    X(void *, mono_object_unbox, (void *))                                                         \
    X(void *, mono_class_get_field_from_name, (void *, const char *))                              \
    X(void, mono_field_get_value, (void *, void *, void *))                                        \
    X(void *, mono_class_get_type, (void *))                                                       \
    X(void *, mono_type_get_object, (void *, void *))                                              \
    X(uintptr_t, mono_array_length, (void *))                                                      \
    X(char *, mono_array_addr_with_size, (void *, int, uintptr_t))                                 \
    X(char *, mono_string_to_utf8, (void *))                                                       \
    X(void, mono_free, (void *))                                                                   \
    X(void *, mono_field_get_value_object, (void *, void *, void *))                               \
    X(void *, mono_class_get_element_class, (void *))                                              \
    X(int, mono_array_element_size, (void *))                                                      \
    X(void *, mono_value_box, (void *, void *, void *))                                            \
    X(void *, mono_string_new, (void *, const char *))                                             \
    X(uintptr_t, mono_gchandle_new_v2, (void *, int))                                              \
    X(void, mono_gchandle_free_v2, (uintptr_t))
#define DECLARE(ret, name, args) static ret(*name) args;
MONO_APIS(DECLARE)
static NSMutableDictionary *attempts;
static NSMutableArray *roots;
static void *domain;
static void *root(void *object) {
    if (object)
        [roots addObject:@(mono_gchandle_new_v2(object, 1))];
    return object;
}
static char *lastResult;
static void fail(NSString *message) {
    @throw [NSException exceptionWithName:@"RuntimeProbe" reason:message userInfo:nil];
}
static void *method(void *klass, const char *name, int count) {
    for (void *k = klass; k; k = mono_class_get_parent(k)) {
        void *m = mono_class_get_method_from_name(k, name, count);
        if (m)
            return m;
    }
    fail([NSString stringWithFormat:@"Missing method %s", name]);
    return NULL;
}
static void *field(void *klass, const char *name) {
    for (void *k = klass; k; k = mono_class_get_parent(k)) {
        void *f = mono_class_get_field_from_name(k, name);
        if (f)
            return f;
    }
    fail([NSString stringWithFormat:@"Missing field %s", name]);
    return NULL;
}
static void *call(void *object, void *klass, const char *name, int count, void **args) {
    void *exception = NULL;
    void *instance = object;
    if (object && mono_class_is_valuetype(mono_object_get_class(object)))
        instance = mono_object_unbox(object);
    void *value = mono_runtime_invoke(method(klass, name, count), instance, args, &exception);
    if (exception)
        fail([NSString stringWithFormat:@"Managed exception in %s", name]);
    return root(value);
}
static void *get(void *object, const char *name) {
    if (!object)
        fail(@"Missing object");
    return call(object, mono_object_get_class(object), name, 0, NULL);
}
static BOOL truth(void *value) {
    if (!value)
        fail(@"Missing Boolean result");
    return *(uint8_t *)mono_object_unbox(value) != 0;
}
static int integer(void *value) {
    if (!value)
        fail(@"Missing integer result");
    return *(int32_t *)mono_object_unbox(value);
}
static void *reference(void *object, const char *name) {
    if (!object)
        fail(@"Missing field owner");
    void *value = NULL;
    mono_field_get_value(object, field(mono_object_get_class(object), name), &value);
    return value;
}
static BOOL flag(void *object, const char *name) {
    if (!object)
        fail(@"Missing flag owner");
    uint8_t value = 0;
    mono_field_get_value(object, field(mono_object_get_class(object), name), &value);
    return value != 0;
}
static BOOL active(void *component) {
    return component && truth(get(get(component, "get_gameObject"), "get_activeInHierarchy"));
}
static NSString *stringValue(void *value) {
    if (!value)
        return nil;
    char *text = mono_string_to_utf8(value);
    NSString *result = text ? [NSString stringWithUTF8String:text] : nil;
    if (text)
        mono_free(text);
    return result;
}
static BOOL shopPending(void *shop) {
    return !shop || flag(shop, "_openingChest") ||
           flag(reference(shop, "_shopItem"), "_waitingForServer");
}

static void *valueField(void *object, const char *name) {
    if (!object)
        fail(@"Missing value-field owner");
    return root(
        mono_field_get_value_object(domain, field(mono_object_get_class(object), name), object));
}
static void *staticValue(void *klass, const char *name) {
    return root(mono_field_get_value_object(domain, field(klass, name), NULL));
}
static NSString *userID(void *user) {
    void *id = get(user, "get_SteamId");
    if (!id)
        fail(@"Missing Steam identity");
    return [NSString stringWithFormat:@"%llu", *(unsigned long long *)mono_object_unbox(id)];
}
static id readiness(void *member, const char *key) {
    void *text = root(mono_string_new(domain, key)), *args[] = {text};
    NSString *s = stringValue(call(member, mono_object_get_class(member), "get_Item", 1, args));
    s = [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (s && [s caseInsensitiveCompare:@"true"] == NSOrderedSame)
        return @YES;
    if (s && [s caseInsensitiveCompare:@"false"] == NSOrderedSame)
        return @NO;
    return NSNull.null;
}
static NSString *targetKey(NSString *user, int type) {
    return [NSString stringWithFormat:@"%@:%d", user, type];
}
static NSArray *affordability(void *normal, void *emote) {
    return @[ @(truth(get(normal, "get_CanAffordChest"))),
              @(truth(get(emote, "get_CanAffordChest"))) ];
}
static NSDictionary *chestState(NSString *owner, int type, id ready, void *shop, BOOL local) {
    (void)owner;
    NSMutableDictionary *result = [@{
        @"type" : @(type),
        @"ready" : ready,
        @"attemptBlocked" : @NO,
        @"affordable" : @(truth(get(shop, "get_CanAffordChest"))),
        @"pending" : local ? @(shopPending(shop)) : NSNull.null
    } mutableCopy];
    if (local) {
        result[@"remainingSeconds"] = @(integer(valueField(shop, "StockRefreshTimeLeft")));
        result[@"periodSeconds"] = @(integer(valueField(shop, "_stockRefreshTime")));
    }
    return result;
}
static NSDictionary *snapshot(void *shopClass, void *petsClass, void *heathen,
                              BOOL membershipOnly) {

    void *normal = staticValue(shopClass, "NormalShop"),
         *emote = staticValue(shopClass, "EmoteShop"), *pets = staticValue(petsClass, "Instance");
    if (!normal || !emote || !pets || !flag(pets, "_init"))
        fail(@"Live game instances not initialized");
    void *userClass = mono_class_from_name(heathen, "Heathen.SteamworksIntegration", "UserData");
    void *lobbyClass = mono_class_from_name(heathen, "Heathen.SteamworksIntegration", "LobbyData");
    if (!userClass || !lobbyClass)
        fail(@"Lobby class contract changed");
    void *me = call(NULL, userClass, "get_Me", 0, NULL);
    void *lobby = staticValue(lobbyClass, "Current");
    NSString *myID = userID(me);
    if ([myID isEqual:@"0"])
        fail(@"Local Steam identity unavailable");
    void *shops[] = {normal, emote};
    NSMutableArray *users = [NSMutableArray array];
    NSMutableDictionary *local =
        [@{@"id" : myID,
           @"name" : stringValue(get(me, "get_Name")) ?: @"local",
           @"local" : @YES} mutableCopy];
    if (!membershipOnly)
        local[@"chests"] = @[
            chestState(myID, 0, @(flag(normal, "ChestIsReady")), normal, YES),
            chestState(myID, 1, @(flag(emote, "ChestIsReady")), emote, YES)
        ];
    [users addObject:local];
    NSString *lobbyID = @"0";
    BOOL localInLobby = NO;
    NSUInteger memberCount = 0;
    if (lobby && truth(get(lobby, "get_IsValid"))) {
        void *lid = get(lobby, "get_SteamId");
        lobbyID =
            [NSString stringWithFormat:@"%llu", *(unsigned long long *)mono_object_unbox(lid)];
        void *members = get(lobby, "get_Members");
        if (!members)
            fail(@"Lobby membership unavailable");
        uintptr_t count = mono_array_length(members);
        if (count > 1000)
            fail(@"Unexpected lobby member count");
        memberCount = count;
        void *arrayClass = mono_object_get_class(members),
             *memberClass = mono_class_get_element_class(arrayClass);
        int size = mono_array_element_size(arrayClass);
        if (size <= 0 || !mono_class_is_valuetype(memberClass))
            fail(@"Lobby array contract changed");
        NSMutableSet *seen = [NSMutableSet setWithObject:myID];
        for (uintptr_t i = 0; i < count; i++) {
            void *member = root(
                mono_value_box(domain, memberClass, mono_array_addr_with_size(members, size, i)));
            void *user = valueField(member, "user");
            NSString *id = userID(user);
            if ([id isEqual:@"0"])
                fail(@"Invalid lobby member identity");
            if ([id isEqual:myID])
                localInLobby = YES;
            if ([seen containsObject:id])
                continue;
            [seen addObject:id];
            NSMutableDictionary *record =
                [@{@"id" : id,
                   @"name" : stringValue(get(user, "get_Name")) ?: id,
                   @"local" : @NO} mutableCopy];
            if (!membershipOnly)
                record[@"chests"] = @[
                    chestState(id, 0, readiness(member, "chest_ready"), shops[0], NO),
                    chestState(id, 1, readiness(member, "emote_chest_ready"), shops[1], NO)
                ];
            [users addObject:record];
        }
    }
    if (!localInLobby && users.count > 1)
        [users removeObjectsInRange:NSMakeRange(1, users.count - 1)];
    return @{
        @"lobby" : lobbyID,
        @"localUser" : myID,
        @"localInLobby" : @(localInLobby),
        @"memberCount" : @(memberCount),
        @"users" : users,
        @"affordableByType" : affordability(normal, emote),
        @"pets" : @(integer(get(pets, "get_Current")))
    };
}

static NSMutableDictionary *run_request(NSString *app, NSDictionary *request,
                                        int64_t *batchBalance, BOOL (^canRun)(void)) {
    @autoreleasepool {
        NSMutableDictionary *result = [@{@"version" : @1, @"attempted" : @NO} mutableCopy];
        BOOL attachedHere = NO;
        void *thread = NULL;
        roots = [NSMutableArray array];
        if (!attempts)
            attempts = [NSMutableDictionary dictionary];
        @try {
#define BIND(ret, name, args)                                                                      \
    name = dlsym(RTLD_DEFAULT, #name);                                                             \
    if (!name)                                                                                     \
        fail(@"Missing export " @ #name);
            MONO_APIS(BIND)
            if (!NSThread.isMainThread)
                fail(@"Request is not on the Unity main queue");
            if (![request isKindOfClass:NSDictionary.class])
                fail(@"Invalid request");
            NSString *action = request[@"action"];
            if (![@[ @"snapshot", @"members", @"balance", @"prepare", @"open" ] containsObject:action])
                fail(@"Unknown action");
            domain = mono_get_root_domain();
            if (!domain)
                fail(@"No existing Mono domain");
            attachedHere = mono_thread_current() == NULL;
            thread = mono_thread_attach(domain);
            if (!thread)
                fail(@"Mono thread attach failed");
            NSString *base = [app stringByAppendingPathComponent:@"Contents/Resources/Data/Managed"];
            void *assembly = mono_domain_assembly_open(
                domain, [[base stringByAppendingPathComponent:@"Assembly-CSharp.dll"] UTF8String]);
            void *ha = mono_domain_assembly_open(
                domain,
                [[base stringByAppendingPathComponent:@"Heathen.Steamworks.dll"] UTF8String]);
            if (!assembly || !ha)
                fail(@"Installed game assemblies unavailable");
            void *image = mono_assembly_get_image(assembly), *heathen = mono_assembly_get_image(ha);
            void *shopClass = mono_class_from_name(image, "BongoCat", "Shop"),
                 *petsClass = mono_class_from_name(image, "BongoCat", "Pets");
            if (!shopClass || !petsClass)
                fail(@"Game class contract changed");
            NSDictionary *state;
            if ([action isEqual:@"balance"]) {
                void *pets = staticValue(petsClass, "Instance");
                if (!pets || !flag(pets, "_init"))
                    fail(@"Live game instances not initialized");
                void *userClass = mono_class_from_name(heathen, "Heathen.SteamworksIntegration",
                                                       "UserData");
                if (!userClass)
                    fail(@"Local Steam identity unavailable");
                NSString *identity = userID(call(NULL, userClass, "get_Me", 0, NULL));
                if ([identity isEqual:@"0"])
                    fail(@"Local Steam identity unavailable");
                state = @{
                    @"pets" : @(integer(get(pets, "get_Current"))),
                    @"localUser" : identity
                };
                if ([request[@"includeAffordability"] boolValue]) {
                    void *normal = staticValue(shopClass, "NormalShop");
                    void *emote = staticValue(shopClass, "EmoteShop");
                    if (normal && emote) {
                        NSMutableDictionary *sample = [state mutableCopy];
                        sample[@"affordableByType"] = affordability(normal, emote);
                        state = sample;
                    }
                }
            } else {
                state = snapshot(shopClass, petsClass, heathen, [action isEqual:@"members"]);
            }
            result[@"state"] = state;
            result[@"status"] = @"ok";
            if ([action isEqual:@"open"] || [action isEqual:@"prepare"]) {
                BOOL prepare = [action isEqual:@"prepare"];
                if (request[@"payer"] && ![state[@"localUser"] isEqual:request[@"payer"]])
                    fail(@"Opening payer changed");
                NSString *owner = request[@"user"];
                NSNumber *kind = request[@"type"];
                NSString *attemptId = request[@"attemptId"];
                if (![owner isKindOfClass:NSString.class] || ![kind isKindOfClass:NSNumber.class] ||
                    (kind.intValue != 0 && kind.intValue != 1))
                    fail(@"Invalid opening identity/category");
                if (!prepare &&
                    (![attemptId isKindOfClass:NSString.class] || attemptId.length != 32))
                    fail(@"Opening requires a unique submission ID");
                NSDictionary *user = nil, *chest = nil;
                for (NSDictionary *u in state[@"users"])
                    if ([u[@"id"] isEqual:owner]) {
                        user = u;
                        break;
                    }
                if (!user)
                    fail(@"Target left the lobby; no substitution");
                if (request[@"lobby"] && ![user[@"local"] boolValue] &&
                    ![state[@"lobby"] isEqual:request[@"lobby"]])
                    fail(@"Opening lobby changed");
                if (![user[@"local"] boolValue] && ![state[@"localInLobby"] boolValue])
                    fail(@"Local user is not in this lobby");
                for (NSDictionary *c in user[@"chests"])
                    if ([c[@"type"] isEqual:kind]) {
                        chest = c;
                        break;
                    }
                if (!prepare && [attempts[targetKey(owner, kind.intValue)] isEqual:attemptId]) {
                    result[@"status"] = @"already-attempted";
                    result[@"transportUncertain"] = @YES;
                } else if (!prepare && (!chest || chest[@"ready"] == NSNull.null ||
                                        ![chest[@"ready"] boolValue]))
                    result[@"status"] = @"not-ready";
                else if (!prepare && [user[@"local"] boolValue] && [chest[@"pending"] boolValue])
                    result[@"status"] = @"pending";
                else if (!prepare && ![chest[@"affordable"] boolValue])
                    result[@"status"] = @"insufficient-pets";
                else {
                    void *chosen = NULL;
                    const char *entry = NULL;
                    int type = kind.intValue;
                    if ([user[@"local"] boolValue]) {
                        chosen = staticValue(shopClass, type == 1 ? "EmoteShop" : "NormalShop");
                        if (!prepare && (!truth(get(chosen, "get_CanGetShownChest")) ||
                                         !active(reference(chosen, "_shopItem"))))
                            fail(@"Local chest is hidden; no forced Buy");
                        entry = "OnClick";
                    } else {
                        void *refs = mono_class_from_name(image, "BongoCat.Multiplayer",
                                                          "MultiplayerLobbyReferences");
                        void *instances = refs ? staticValue(refs, "GameplayInstances") : NULL;
                        void *core = mono_domain_assembly_open(
                            domain,
                            [[base stringByAppendingPathComponent:@"UnityEngine.CoreModule.dll"]
                                UTF8String]);
                        void *resources = core ? mono_class_from_name(mono_assembly_get_image(core),
                                                                      "UnityEngine", "Resources")
                                               : NULL;
                        void *componentClass = mono_class_from_name(image, "BongoCat.Multiplayer",
                                                                    "OpenChestForMember");
                        if (!instances || !resources || !componentClass)
                            fail(@"Friend instance contract unavailable");
                        void *values = get(instances, "get_Values"),
                             *enumerator = get(values, "GetEnumerator"), *player = NULL;
                        while (truth(get(enumerator, "MoveNext"))) {
                            void *candidate = get(enumerator, "get_Current"),
                                 *su = reference(candidate, "steamUserData");
                            if (su && [userID(get(su, "get_Data")) isEqual:owner]) {
                                player = candidate;
                                break;
                            }
                        }
                        if (!player)
                            fail(@"Friend has no spawned instance");
                        void *typeObject = root(
                                 mono_type_get_object(domain, mono_class_get_type(componentClass))),
                             *args[] = {typeObject};
                        void *objects = call(NULL, resources, "FindObjectsOfTypeAll", 1, args);
                        if (!objects || mono_array_length(objects) > 2000)
                            fail(@"Unexpected chest component array");
                        for (uintptr_t i = 0; i < mono_array_length(objects); i++) {
                            void *component =
                                *(void **)mono_array_addr_with_size(objects, sizeof(void *), i);
                            void *su = reference(component, "_targetUser");
                            if (!su || ![userID(get(su, "get_Data")) isEqual:owner])
                                continue;
                            if (integer(valueField(component, "_chestType")) != type)
                                continue;
                            // Chest UI can live outside the cat's transform tree; validate scene
                            // and bound lobby identity.
                            void *scene = get(get(component, "get_gameObject"), "get_scene");
                            if (!truth(get(scene, "IsValid")) || !truth(get(scene, "get_isLoaded")))
                                continue;
                            void *visibility = reference(component, "_setChestActive");
                            void *binding =
                                visibility ? reference(visibility, "_lobbyMemberData") : NULL;
                            if (!binding || ![userID(valueField(get(binding, "get_Data"), "user"))
                                                isEqual:owner])
                                continue;
                            if (chosen)
                                fail(@"Ambiguous friend chest components");
                            chosen = component;
                        }
                        if (!chosen)
                            fail(@"No matching friend category component");
                        void *visibility = reference(chosen, "_setChestActive");
                        if (!prepare) {
                            if (flag(chosen, "_hasClicked"))
                                fail(@"Friend category already submitted");
                            if (!visibility)
                                fail(@"Friend category visibility unavailable");
                            if (flag(visibility, "_frozen"))
                                fail(@"Friend category frozen");
                        }
                        entry = "OnClicked";
                    }
                    result[@"user"] = owner;
                    result[@"type"] = kind;
                    result[@"entry"] = @(entry);
                    if (prepare)
                        result[@"status"] = @"resolved";
                    else {
                        void *pets = staticValue(petsClass, "Instance");
                        BOOL local = [user[@"local"] boolValue];
                        int64_t price = 0, available = 0;
                        if (batchBalance || !local) {
                            void *senderShop =
                                staticValue(shopClass, type == 1 ? "EmoteShop" : "NormalShop");
                            price = integer(valueField(reference(senderShop, "_shopItem"), "Price"));
                            result[@"price"] = @(price);
                        }
                        if (batchBalance) {
                            available = MIN(*batchBalance, (int64_t)integer(get(pets, "get_Current")));
                            if (price <= 0 || price > available)
                                fail(@"Insufficient balance for this batch target");
                        }
                        if (!local) {
                            result[@"totalSpentBefore"] =
                                @(integer(valueField(pets, "_totalSpent")));
                        }
                        if ((canRun && !canRun()) ||
                            (request[@"expiresUnixTime"] &&
                             NSDate.date.timeIntervalSince1970 >
                                 [request[@"expiresUnixTime"] doubleValue]))
                            fail(@"Request expired or connection closed before resource invocation");
                        // Mark only after all non-consuming reads, immediately before invocation.
                        if (batchBalance)
                            *batchBalance = available - price;
                        attempts[targetKey(owner, type)] = attemptId;
                        result[@"attempted"] = @YES;
                        result[@"invocationUnixTime"] = @(NSDate.date.timeIntervalSince1970);
                        call(chosen, mono_object_get_class(chosen), entry, 0, NULL);
                        result[@"status"] = @"submitted";
                        result[@"invocationReturnedUnixTime"] =
                            @(NSDate.date.timeIntervalSince1970);
                        if (!local) {
                            result[@"totalSpentAfter"] =
                                @(integer(valueField(pets, "_totalSpent")));
                            result[@"hasClicked"] = @(flag(chosen, "_hasClicked"));
                        }
                        result[@"petsAfterImmediate"] = @(integer(get(pets, "get_Current")));
                    }
                }
            }
        } @catch (NSException *error) {
            result[@"status"] = @"error";
            result[@"error"] = error.reason ?: @"Unknown runtime error";
        } @finally {
            for (NSNumber *handle in roots)
                mono_gchandle_free_v2(handle.unsignedLongLongValue);
            roots = nil;
            if (attachedHere && thread)
                mono_thread_detach(thread);
        }
        return result;
    }
}

static NSDictionary *open_batch(NSString *app, NSDictionary *request, BOOL (^canRun)(void)) {
    NSArray *targets = request[@"targets"];
    if (![targets isKindOfClass:NSArray.class] || targets.count == 0 || targets.count > 2002 ||
        ![request[@"payer"] isKindOfClass:NSString.class] ||
        ![request[@"expiresUnixTime"] isKindOfClass:NSNumber.class])
        return @{@"version" : @1, @"status" : @"error", @"attempted" : @NO,
                 @"error" : @"Invalid opening batch"};
    NSMutableArray *receipts = [NSMutableArray arrayWithCapacity:targets.count];
    int64_t balance = INT64_MAX;
    for (NSDictionary *target in targets) {
        if (![target isKindOfClass:NSDictionary.class] ||
            ![target[@"attemptId"] isKindOfClass:NSString.class])
            continue;
        NSMutableDictionary *item = [target mutableCopy];
        item[@"action"] = @"open";
        item[@"payer"] = request[@"payer"];
        item[@"lobby"] = request[@"lobby"];
        item[@"expiresUnixTime"] = request[@"expiresUnixTime"];
        NSMutableDictionary *receipt =
            ((canRun && !canRun()) ||
             NSDate.date.timeIntervalSince1970 > [item[@"expiresUnixTime"] doubleValue])
                ? [@{@"status" : @"expired", @"attempted" : @NO} mutableCopy]
                : run_request(app, item, &balance, canRun);
        [receipt removeObjectForKey:@"state"];
        receipt[@"attemptId"] = item[@"attemptId"];
        [receipts addObject:receipt];
    }
    return @{@"version" : @1, @"status" : @"ok", @"results" : receipts};
}

__attribute__((visibility("hidden"))) NSDictionary *
bongo_runtime_execute(NSString *app, NSDictionary *request, BOOL (^canRun)(void)) {
    if (![request isKindOfClass:NSDictionary.class])
        return @{@"version" : @1, @"status" : @"error", @"attempted" : @NO,
                 @"error" : @"Invalid request"};
    if (canRun && !canRun())
        return @{@"version" : @1, @"status" : @"expired", @"attempted" : @NO};
    if ([request[@"action"] isEqual:@"open-batch"])
        return open_batch(app, request, canRun);
    return run_request(app, request, NULL, canRun);
}

__attribute__((visibility("default"))) const char *bongo_runtime_request(const char *app,
                                                                         const char *json) {
    @autoreleasepool {
        NSDictionary *request =
            [NSJSONSerialization JSONObjectWithData:[[NSString stringWithUTF8String:json]
                                                        dataUsingEncoding:NSUTF8StringEncoding]
                                            options:0
                                              error:nil];
        NSDictionary *result = bongo_runtime_execute([NSString stringWithUTF8String:app], request, nil);
        NSData *data = [NSJSONSerialization dataWithJSONObject:result
                                                       options:NSJSONWritingSortedKeys
                                                         error:nil];
        free(lastResult);
        lastResult = calloc(data.length + 1, 1);
        if (lastResult)
            [data getBytes:lastResult length:data.length];
        return lastResult ?: "{\"status\":\"error\",\"error\":\"Result allocation failed\"}";
    }
}
__attribute__((destructor)) static void release_result(void) {
    free(lastResult);
    lastResult = NULL;
}
