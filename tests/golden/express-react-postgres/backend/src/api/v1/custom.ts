// Custom endpoints (designed in docs/api/openapi.yaml). Created by SDLC Forge; this file is yours:
// implement the stubs. backend_generate only refreshes the imports region and appends stubs for new
// endpoints.
// sdlc-forge:begin imports
import { NotImplementedYetError } from "../../core/errors.js";
import { OrderRead } from "../../models/order.js";
import { Router } from "../routing.js";
// sdlc-forge:end imports

export const router = new Router();

// Pay
router.post(
  "/api/v1/orders/{order_id}/pay",
  {
    operationId: "post_orders_by_order_id_pay",
    summary: "Pay",
    auth: true,
    params: { order_id: "int" },
    response: OrderRead,
    status: 201,
  },
  async () => {
    // TODO: implement (designed in docs/api/openapi.yaml). Keep the logic in a service.
    throw new NotImplementedYetError("Not implemented yet: Pay");
  },
);
