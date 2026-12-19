package com.demo.order;

import io.github.resilience4j.retry.annotation.Retry;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestHeader;

@FeignClient(name = "product-service")
interface ProductClient {
    @GetMapping("/products/{id}")
    String getProduct(Long id);

    @PostMapping("/stock/deduct")
    void deductStock(@RequestHeader("Idempotency-Key") String idempotencyKey, Long id);
}

@Service
class OrderService {
    private final ProductClient productClient;
    OrderService(ProductClient productClient) { this.productClient = productClient; }

    @Retry(name = "productQuery")
    public String query(Long id) {
        return productClient.getProduct(id);
    }
}
