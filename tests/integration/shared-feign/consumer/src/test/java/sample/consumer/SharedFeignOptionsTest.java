package sample.consumer;

import feign.Client;
import feign.Response;
import feign.codec.Decoder;
import feign.codec.StringDecoder;
import org.junit.jupiter.api.Test;
import org.springframework.boot.autoconfigure.AutoConfigurations;
import org.springframework.boot.autoconfigure.context.PropertyPlaceholderAutoConfiguration;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;
import org.springframework.cloud.openfeign.FeignAutoConfiguration;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

class SharedFeignOptionsTest {
    @Test
    void separateCallersUseTheirOwnTimeouts() {
        var observations = new ArrayList<String>();
        Client recording = (request, options) -> {
            // 记录真实Feign传递的Options，合成响应避免访问外网。
            observations.add(options.connectTimeoutMillis() + ":" + options.readTimeoutMillis());
            return Response.builder().request(request).status(200).reason("OK")
                .headers(Map.of()).body("synthetic inventory", StandardCharsets.UTF_8).build();
        };
        var runner = new ApplicationContextRunner()
            .withConfiguration(AutoConfigurations.of(
                PropertyPlaceholderAutoConfiguration.class, FeignAutoConfiguration.class))
            .withUserConfiguration(ConsumerConfiguration.class)
            .withBean(Client.class, () -> recording)
            .withBean(Decoder.class, StringDecoder::new);

        runner.withPropertyValues(
            "spring.cloud.openfeign.client.config.inventory.connectTimeout=500",
            "spring.cloud.openfeign.client.config.inventory.readTimeout=1400")
            .run(context -> {
                assertThat(context).hasNotFailed();
                assertThat(context.getBean(UseInventory.class).execute()).isEqualTo("synthetic inventory");
            });
        runner.withPropertyValues(
            "spring.cloud.openfeign.client.config.inventory.connectTimeout=900",
            "spring.cloud.openfeign.client.config.inventory.readTimeout=2800")
            .run(context -> {
                assertThat(context).hasNotFailed();
                assertThat(context.getBean(UseInventory.class).execute()).isEqualTo("synthetic inventory");
            });
        assertThat(observations).containsExactly("500:1400", "900:2800");
        System.out.println("SHARED_FEIGN_OPTIONS=" + observations);
    }
}
