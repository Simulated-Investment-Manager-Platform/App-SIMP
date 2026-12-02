"use client";

import { useParams } from "next/navigation";

import { OrderHistoryView } from "@/components/OrderHistory";

/** One order's full execution history: how it was executed, what was and was not, and what each fill cost. */
export default function OrderPage() {
  const { pmOrderId } = useParams<{ pmOrderId: string }>();
  return <OrderHistoryView pmOrderId={pmOrderId} />;
}
