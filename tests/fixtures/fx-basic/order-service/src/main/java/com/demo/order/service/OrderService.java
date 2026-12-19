package com.demo.order.service;

import com.demo.order.client.ProductClient;
import io.github.resilience4j.retry.annotation.Retry;
import org.springframework.stereotype.Service;
import org.springframework.context.annotation.Configuration;
import org.springframework.cloud.openfeign.EnableFeignClients;

@Configuration
@EnableFeignClients(clients = ProductClient.class)
class ClientConfiguration {}

@Service
public class OrderService {

    private final ProductClient productClient;

    public OrderService(ProductClient productClient) {
        this.productClient = productClient;
    }

    @Retry(name = "productClient")
    public String placeOrder(Long productId) {
        String p = productClient.getProduct(productId);
        productClient.deductStock(productId, 1);
        return p;
    }
}
