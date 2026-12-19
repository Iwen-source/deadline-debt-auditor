package local.audit;

import java.util.concurrent.atomic.AtomicInteger;
import io.github.resilience4j.retry.annotation.Retry;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.aop.support.AopUtils;
import org.springframework.boot.WebApplicationType;
import org.springframework.boot.autoconfigure.EnableAutoConfiguration;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.context.ConfigurableApplicationContext;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import static org.junit.jupiter.api.Assertions.*;

/** 验证真实 Spring 代理上的重试作用域；不连接业务服务。 */
class RetryScopeTest {
    static ConfigurableApplicationContext context;
    static Scenarios scenarios;
    static final AtomicInteger firstCalls = new AtomicInteger();
    static final AtomicInteger secondCalls = new AtomicInteger();
    static final AtomicInteger plainCalls = new AtomicInteger();
    static final AtomicInteger getCalls = new AtomicInteger();
    static final AtomicInteger postCalls = new AtomicInteger();

    @BeforeAll
    static void start() {
        context = new SpringApplicationBuilder(App.class).web(WebApplicationType.NONE).properties(
            "spring.main.banner-mode=off", "logging.level.root=WARN",
            "resilience4j.retry.instances.r.max-attempts=3",
            "resilience4j.retry.instances.r.wait-duration=1ms",
            "resilience4j.retry.instances.configuredOnly.max-attempts=3",
            "resilience4j.retry.instances.configuredOnly.wait-duration=1ms"
        ).run();
        scenarios = context.getBean(Scenarios.class);
        assertTrue(AopUtils.isAopProxy(scenarios), "必须通过真实的 Spring AOP 代理验证");
    }

    @BeforeEach
    void reset() {
        firstCalls.set(0); secondCalls.set(0); plainCalls.set(0);
        getCalls.set(0); postCalls.set(0);
    }

    @AfterAll
    static void close() { if (context != null) context.close(); }

    @Test
    void independentRetryMethodsEachExecuteThreeTimes() {
        assertThrows(IllegalStateException.class, () -> scenarios.first());
        assertEquals(3, firstCalls.get());
        assertEquals(0, secondCalls.get());
        assertThrows(IllegalStateException.class, () -> scenarios.second());
        assertEquals(3, secondCalls.get());
        assertEquals(3, firstCalls.get());
        System.out.println("OBSERVED independent methods: first=3, second=3; no 9x nesting");
    }

    @Test
    void configuredInstanceAloneDoesNotRetryPlainMethod() {
        assertThrows(IllegalStateException.class, () -> scenarios.configuredOnly());
        assertEquals(1, plainCalls.get());
        System.out.println("OBSERVED configured instance without annotation: attempts=1");
    }

    @Test
    void getAnnotationDoesNotRetrySeparatePostMethod() {
        assertThrows(IllegalStateException.class, () -> scenarios.query());
        assertThrows(IllegalStateException.class, () -> scenarios.deduct());
        assertEquals(3, getCalls.get());
        assertEquals(1, postCalls.get());
        System.out.println("OBSERVED GET annotated=3, separate POST unannotated=1");
    }

    @Configuration(proxyBeanMethods = false)
    @EnableAutoConfiguration
    static class App {
        @Bean Scenarios scenarios() { return new Scenarios(); }
    }

    public static class Scenarios {
        @Retry(name = "r")
        public String first() { firstCalls.incrementAndGet(); throw new IllegalStateException("controlled failure"); }
        @Retry(name = "r")
        public String second() { secondCalls.incrementAndGet(); throw new IllegalStateException("controlled failure"); }
        public String configuredOnly() { plainCalls.incrementAndGet(); throw new IllegalStateException("controlled failure"); }
        @Retry(name = "r")
        @GetMapping("/query")
        public String query() { getCalls.incrementAndGet(); throw new IllegalStateException("controlled failure"); }
        @PostMapping("/deduct")
        public String deduct() { postCalls.incrementAndGet(); throw new IllegalStateException("controlled failure"); }
    }
}
