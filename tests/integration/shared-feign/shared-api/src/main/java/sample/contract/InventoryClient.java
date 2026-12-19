package sample.contract;

import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;

@FeignClient(name = "inventory", url = "http://synthetic.invalid")
public interface InventoryClient {
    @GetMapping("/items")
    String read();
}
