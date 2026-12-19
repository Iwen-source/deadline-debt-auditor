package sample.consumer;

import sample.contract.InventoryClient;

public class UseInventory {
    private final InventoryClient inventory;

    public UseInventory(InventoryClient inventory) {
        this.inventory = inventory;
    }

    public String execute() {
        return inventory.read();
    }
}
