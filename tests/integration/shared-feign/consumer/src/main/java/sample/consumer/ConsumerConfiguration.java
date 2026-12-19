package sample.consumer;

import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;
import sample.contract.InventoryClient;

@Configuration(proxyBeanMethods = false)
@EnableFeignClients(clients = InventoryClient.class)
@Import(UseInventory.class)
public class ConsumerConfiguration {
}
